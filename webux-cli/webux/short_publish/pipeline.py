from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from .models import (
    Job,
    DEFAULT_AD_PLACEMENT,
    DEFAULT_VIDEO_SOURCE_PATH,
    normalize_ad_placement,
    resolve_ad_video,
)
from .utils import (
    _load_publish_cfg,
    _save_meta,
    _yt,
    _message,
    _pr,
    _video,
    _sound,
    _stem,
    _ass_to_plain_text,
    _get_video_duration,
    _get_video_duration_cli,
    _sanitize_filename,
    _effective_limit_seconds,
    _parse_timestamp,
    SHORTS_MAX_SECONDS,
    _run,
    _extract_video_id,
    _job_env,
)
from .state import set_active_job, clear_active_job, set_active_proc, clear_active_proc
from ..video_corpus import maybe_add_to_corpus
from .pool import (
    clear_pool_cut_time,
    set_item_trimmed_duration,
    set_item_upload_duration,
    set_item_upload_result,
)
from common.webux.telegram_targets import (
    DEFAULT_SHORT_ALERT_TEMPLATE,
    render_alert,
)


async def _run_job_safely(coro, job: Job) -> None:
    """Await a pipeline coroutine, turning any unhandled exception into a
    persisted job/step error instead of letting it vanish silently (e.g. when
    scheduled via asyncio.create_task with nothing awaiting the result)."""
    try:
        await coro
    except Exception as exc:
        import traceback
        traceback.print_exc()
        err_text = f"[error] {type(exc).__name__}: {exc}"
        running_step = next((s for s in job.steps if s.status == "running"), None)
        if running_step:
            running_step.status = "error"
            running_step.end_time = time.time()
            running_step.output = f"{running_step.output}\n{err_text}" if running_step.output else err_text
        job.status = "error"
        job.end_time = time.time()
        _save_meta(job)


def _stop_requested(job: Job) -> bool:
    return getattr(job, "stop_requested", False)


def _finish_step(job: Job, step, rc: int) -> bool:
    """Finalize a step after its subprocess returns. Honors a stop request
    (marks the step skipped + 'stopped') before falling back to error on a
    non-zero exit. Returns True when the pipeline must abort."""
    if _stop_requested(job):
        step.status = "skipped"
        step.end_time = time.time()
        step.output = f"{step.output}\n⏹ Stopped by user" if step.output else "⏹ Stopped by user"
        job.status = "stopped"
        job.end_time = time.time()
        _save_meta(job)
        return True
    if rc != 0:
        step.end_time = time.time()
        step.status = "error"
        job.status = "error"
        _save_meta(job)
        return True
    return False


def _duration_label(seconds: float) -> str:
    return f"{seconds:.0f}s ≈ {int(seconds // 60)}:{int(seconds % 60):02d}"


def _positive_duration(seconds: float | None) -> float | None:
    """A measured length. 0 means the probe failed, not a zero-length video."""
    if isinstance(seconds, (int, float)) and seconds > 0:
        return float(seconds)
    return None


async def _record_processed_duration(job: Job, video_path: str) -> float:
    """Probe the renamed/concatenated file that will be uploaded, and expose
    that duration on the job (and its pool item) before the upload step runs."""
    seconds = await _get_video_duration(video_path)
    if not _positive_duration(seconds):
        return 0.0
    job.upload_duration_seconds = seconds
    set_item_upload_duration(job.source, seconds)
    return seconds


async def _record_trimmed_duration(job: Job, video_path: str) -> float:
    """Probe the pre-signature clip and expose that length on the job and pool item."""
    seconds = await _get_video_duration(video_path)
    if not _positive_duration(seconds):
        return 0.0
    job.trimmed_duration_seconds = seconds
    set_item_trimmed_duration(job.source, seconds)
    return seconds


async def _ensure_trimmed_duration(job: Job, content_video: str) -> None:
    """Record the clip length after cut and silence removal, before the outro.

    ``files.no_signature`` is that clip when a signature was concatenated.
    Otherwise the content file itself is the trimmed clip — never the upload
    file once ``signature_appended`` is set, because that file includes the outro.
    """
    if _positive_duration(getattr(job, "trimmed_duration_seconds", None)):
        return
    no_sig = str(job.files.get("no_signature") or "")
    if no_sig and Path(no_sig).expanduser().exists():
        await _record_trimmed_duration(job, str(Path(no_sig).expanduser()))
        return
    if str(job.files.get("signature_appended") or "") == "1" or str(job.files.get("ad_appended") or "") == "1":
        return
    path = str(Path(content_video).expanduser()) if content_video else ""
    if path and Path(path).exists():
        await _record_trimmed_duration(job, path)


def _abort_if_stopped(job: Job, step) -> bool:
    """If a stop was requested, finalize the step + job as stopped and return
    True so the caller can abort the pipeline. Use after a tracked subprocess
    whose own exit code does not decide success/failure (e.g. analysis steps)."""
    if _stop_requested(job):
        step.status = "skipped"
        step.end_time = time.time()
        step.output = (step.output + "\n⏹ Stopped by user") if step.output else "⏹ Stopped by user"
        job.status = "stopped"
        job.end_time = time.time()
        _save_meta(job)
        return True
    return False


async def _run_tracked(job: Job, step, *cmd: str):
    """Run a subprocess as a tracked, interruptible pipeline step.

    Streams stdout/stderr into the step output, registers the process so a
    stop request can terminate it, then finalizes the step. Returns True when
    the pipeline must abort (error or stop)."""
    rc, _ = await _run(job, step, *cmd)
    return _finish_step(job, step, rc)


def _strip_leading_message(text: str, message: str) -> str:
    """Remove one leading copy of ``message`` from ``text``.

    Older profiles duplicated the ad line at the start of their ``signature``
    or pinned-comment text (the same text as ``short_pub_message``). Composing
    must place the ad once, at the very top, without mutating the stored config.
    """
    value = (text or "").strip()
    msg = (message or "").strip()
    if not value or not msg:
        return value
    if value.startswith(msg):
        return value[len(msg):].lstrip()
    return value


def pub_message(pub_cfg: dict) -> str:
    """Return the profile's optional pub message (``short_pub_message``).

    When the job's "Advertise" choice is on, it is the first thing a viewer
    sees: it opens both the YouTube description and the pinned comment, ahead of
    the description prefix, sources, LLM body, signature and comment text.
    """
    return str(pub_cfg.get("short_pub_message", "") or "").strip()


def job_pub_message(job, pub_cfg: dict) -> str:
    """The pub message this job asked to use.

    Empty when the item's "Advertise" box is off: the config defines the
    message, the item decides whether it is used.
    """
    return pub_message(pub_cfg) if getattr(job, "do_add_pub", False) else ""


def compose_description(
    message: str,
    description_prefix: str,
    source_urls: list[str],
    raw_description: str,
    signature: str,
) -> str:
    """Compose the published description with the ad message first, once.

    Order: ad message → description prefix → sources → LLM body → signature.
    Shared with the re-upload path so a target profile's ad message is applied
    to a description built from the raw LLM output. A duplicate leading copy in
    the prefix/body/signature (legacy configs) is stripped before composing.
    """
    message = (message or "").strip()
    prefix = _strip_leading_message(description_prefix, message)
    raw = _strip_leading_message(raw_description, message)
    sig = _strip_leading_message(signature, message)
    parts: list[str] = []
    if message:
        parts.append(message)
    if prefix:
        parts.append(prefix)
    if source_urls:
        parts.append("Sources:\n" + "\n".join(f"- {u}" for u in source_urls))
    if raw:
        parts.append(raw)
    if sig:
        parts.append(sig)
    return "\n\n".join(parts)


def _pinned_comment_cfg(job: Job, pub_cfg: dict) -> tuple[bool, str]:
    """Resolve pinned-comment setting: per-job override wins, else config default.

    ``do_pinned_comment`` is tri-state: ``None`` means "follow the profile's
    config" (job created outside the run form, e.g. redo post-publish), while
    an explicit ``False`` disables the comment even when the config enables it.

    The profile's ad message always comes first in the comment body, once — but
    only when the job's "Advertise" choice is on. When it is on and no comment
    text is configured, the ad message is posted on its own.
    """
    text = (getattr(job, "pinned_comment_text", "") or "").strip()
    choice = getattr(job, "do_pinned_comment", None)
    enabled = bool(pub_cfg.get("short_pinned_comment_enabled", False)) if choice is None else bool(choice)
    if not text:
        text = str(pub_cfg.get("short_pinned_comment_text", "") or "").strip()
    message = job_pub_message(job, pub_cfg)
    if message:
        text = _strip_leading_message(text, message)
        text = f"{message}\n\n{text}" if text else message
    return enabled, text


def _telegram_alert_cfg(job: Job, pub_cfg: dict) -> tuple[bool, str]:
    """Resolve the Telegram alert setting: per-job override wins, else config."""
    choice = getattr(job, "do_telegram_alert", None)
    enabled = (
        bool(pub_cfg.get("short_telegram_alert_enabled", False))
        if choice is None
        else bool(choice)
    )
    target = str(pub_cfg.get("telegram_alert_target", "") or "").strip()
    return enabled, target


async def _maybe_send_telegram_alert(job: Job, video_id: str, step) -> None:
    """Send a Telegram alert for the uploaded Short (warn-only, non-blocking)."""
    if getattr(job, "skip_upload", False):
        return
    if not video_id:
        return
    if _stop_requested(job):
        return
    if getattr(job, "telegram_alert_sent", False):
        return

    pub_cfg = _load_publish_cfg(getattr(job, "profile", None))
    enabled, target = _telegram_alert_cfg(job, pub_cfg)
    if not enabled:
        return
    if not target:
        step.output += (
            "\n⚠ Telegram alert skipped: no telegram_alert_target configured "
            "for this profile."
        )
        _save_meta(job)
        return

    video_url = job.video_url or f"https://www.youtube.com/shorts/{video_id}"
    text = render_alert(
        pub_cfg.get("short_telegram_alert_template", ""),
        default=DEFAULT_SHORT_ALERT_TEMPLATE,
        title=job.title or "",
        url=video_url,
        video_id=video_id,
    )

    print(f"[telegram-alert] target={target}", flush=True)
    try:
        proc = await asyncio.create_subprocess_exec(
            _message(),
            "alert",
            text,
            "--target",
            target,
            "--format",
            "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_job_env(job),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), 90)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise TimeoutError("message alert timed out after 90s")
        if proc.returncode != 0:
            err = (stderr or b"").decode(errors="replace").strip()
            step.output += (
                "\n⚠ Telegram alert failed (non-blocking): "
                f"{err or f'exit {proc.returncode}'}"
            )
            _save_meta(job)
            return
        job.telegram_alert_sent = True
        step.output += f"\n📣 Telegram alert sent to '{target}'"
        _save_meta(job)
    except Exception as exc:
        step.output += f"\n⚠ Telegram alert failed (non-blocking): {exc}"
        _save_meta(job)


async def _maybe_add_to_corpus(job: Job, video_id: str, step) -> None:
    """Index the uploaded video in the corpus (warn-only, never fails the job)."""
    if (
        not getattr(job, "do_add_to_corpus", True)
        or getattr(job, "skip_upload", False)
        or not video_id
    ):
        return
    await maybe_add_to_corpus(
        job,
        video_id,
        step,
        env=_job_env(job),
        duration=getattr(job, "upload_duration_seconds", None),
        save_meta=lambda: _save_meta(job),
    )


async def _maybe_post_pinned_comment(job: Job, video_id: str, step) -> None:
    """Post the configured pinned comment (warn-only, never fails the job).

    Auto-posts a top-level comment via ``youtube comment-post`` so the owner
    can pin it manually in Studio. Failures are appended as warnings only.
    """
    if getattr(job, "skip_upload", False):
        return
    if not video_id:
        return
    if _stop_requested(job):
        return
    if getattr(job, "pinned_comment_id", ""):
        return  # idempotency: already posted (resume/retry)
    pub_cfg = _load_publish_cfg(getattr(job, "profile", None))
    enabled, text = _pinned_comment_cfg(job, pub_cfg)
    if not enabled or not text:
        return
    try:
        proc = await asyncio.create_subprocess_exec(
            _yt(), "comment-post", video_id,
            "--text", text, "--format", "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_job_env(job),
        )
        set_active_proc(proc)
        try:
            stdout, stderr = await proc.communicate()
        finally:
            clear_active_proc()
        if proc.returncode != 0:
            err = (stderr or b"").decode(errors="replace").strip()
            step.output += f"\n⚠ Pinned comment failed (non-blocking): {err or f'exit {proc.returncode}'}"
            _save_meta(job)
            return
        raw = (stdout or b"").decode(errors="replace").strip()
        comment_id = ""
        comment_url = ""
        try:
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
            comment_id = str(data.get("id", "") or data.get("comment_id", ""))
            comment_url = str(data.get("comment_url", ""))
        except Exception:
            comment_id, comment_url = "", ""
        if not comment_url and comment_id:
            comment_url = f"https://www.youtube.com/watch?v={video_id}&lc={comment_id}"
        job.pinned_comment_id = comment_id
        job.pinned_comment_url = comment_url
        files = job.files or {}
        if comment_id:
            files["pinned_comment_id"] = comment_id
        if comment_url:
            files["pinned_comment_url"] = comment_url
        job.files = files
        if comment_url:
            step.output += f"\n💬 Comment posted — pin it manually: {comment_url}"
        elif comment_id:
            step.output += f"\n💬 Comment posted (id {comment_id}) — pin it manually in Studio"
        else:
            step.output += "\n💬 Comment posted — pin it manually in Studio"
        _save_meta(job)
    except Exception as exc:
        step.output += f"\n⚠ Pinned comment failed (non-blocking): {exc}"
        _save_meta(job)


async def _run_pipeline_from(job: Job, from_step: int) -> None:
    set_active_job(job)
    old_profile = os.environ.get("FASTMARKET_PROFILE")
    if getattr(job, "profile", ""):
        os.environ["FASTMARKET_PROFILE"] = job.profile
    try:
        await _run_pipeline_core(job, from_step)
    finally:
        if old_profile is None:
            os.environ.pop("FASTMARKET_PROFILE", None)
        else:
            os.environ["FASTMARKET_PROFILE"] = old_profile
        clear_active_job()


async def _run_pipeline_core(job: Job, from_step: int) -> None:
    # A re-upload (from_step >= 4) only needs the processed final video, not the
    # original source: that file may have been archived/moved after publishing.
    if from_step < 4 and not Path(job.source).expanduser().exists():
        job.status = "error"
        job.end_time = time.time()
        _save_meta(job)
        return
    stem = _stem(job.source)
    pub_cfg = _load_publish_cfg(getattr(job, "profile", None))
    d = Path(pub_cfg.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH)).expanduser().resolve()

    for i in range(from_step):
        if job.steps[i].status == "pending":
            job.steps[i].status = "skipped"

    current_video = job.source
    if from_step > 0:
        # Retry with no usable processed files: fall back to step 0 so silence
        # removal re-runs instead of measuring the original source at upload.
        _known = [v for v in (job.files or {}).values() if v and Path(str(v)).expanduser().exists()]
        if not _known:
            _cands = [
                d / f"{stem}_nosilence.mp4",
                d / f"{stem}_subtitled.mp4",
                d / f"{stem}_cut.mp4",
            ]
            _found: str | None = None
            for _c in _cands:
                if _c.exists():
                    _found = str(_c)
                    break
            if _found:
                job.files["no_silence"] = _found
                current_video = _found
            else:
                from_step = 0
                for _s in job.steps:
                    if _s.status == "skipped":
                        _s.status = "pending"

    # ── Video CLI path for steps 0-2 ──────────────────────────────────────────
    if from_step <= 0:
        s0 = job.steps[0]
        s0.start_time = time.time()
        s0.status = "running"
        s0.progress = 0.0

        # ── Cut video tail (optional, one-time, before any other step) ──
        if job.cut_time:
            seconds = _parse_timestamp(job.cut_time)
            if seconds is None:
                s0.end_time = time.time()
                s0.status = "error"
                s0.output = f"[error] Invalid cut time: {job.cut_time!r} (use MM:SS or seconds)"
                job.status = "error"
                job.end_time = time.time()
                _save_meta(job)
                return
            cut_path = str(d / f"{stem}_cut.mp4")
            cmd = [_video(), "cut", job.source, "-o", cut_path, "-t", job.cut_time]
            if await _run_tracked(job, s0, *cmd):
                return
            current_video = cut_path
            job.files["cut"] = cut_path
            s0.output += f"\n✂ Cut at {job.cut_time}"
            # One-time cut done — clear the field everywhere so resume/re-run won't re-cut
            job.cut_time = ""
            _save_meta(job)
            clear_pool_cut_time(job.source)
        elif job.files.get("cut", "") and Path(job.files["cut"]).exists():
            # Re-entering step 0 after a prior cut already ran (e.g. pool retry):
            # reuse the existing cut file instead of the untouched original.
            current_video = job.files["cut"]

        # ── Remove silence (optional, modal-aware) ──
        if job.do_remove_silence:
            out_path = str(d / f"{stem}_nosilence.mp4")
            cmd = [_video(), "remove-silence", current_video, "-o", out_path]
            if job.use_modal:
                cmd.append("--modal")
            if await _run_tracked(job, s0, *cmd):
                return
            duration = await _get_video_duration(out_path)
            if not _positive_duration(duration):
                s0.end_time = time.time(); s0.status = "error"
                s0.output += "\n[error] Could not measure video duration after silence removal."
                job.status = "error"
                job.end_time = time.time()
                _save_meta(job)
                return
            # Publish the clip length now, so the pool row shows video time
            # (min:sec) instead of how long this step took to run.
            job.upload_duration_seconds = duration
            set_item_upload_duration(job.source, duration)
            # Subtract the ad/signature videos appended later (step 3): they
            # would otherwise push the final upload past YouTube's 3-min limit.
            sig_duration = 0.0
            if job.do_add_signature:
                sig_path = pub_cfg.get("signature_video_path", "").strip()
                if sig_path:
                    sig_path_obj = Path(sig_path).expanduser()
                    if sig_path_obj.exists():
                        sig_duration = await _get_video_duration(str(sig_path_obj))
            ad_duration = 0.0
            if getattr(job, "do_add_pub", False):
                ad_path = resolve_ad_video(
                    pub_cfg, str(getattr(job, "ad_video", "") or "")
                )
                if ad_path:
                    ad_path_obj = Path(ad_path).expanduser()
                    if ad_path_obj.exists():
                        ad_duration = await _get_video_duration(str(ad_path_obj))
            effective_limit = _effective_limit_seconds(sig_duration + ad_duration)
            duration_note = "signature + ad" if ad_duration > 0 else "signature"
            if duration > effective_limit:
                s0.end_time = time.time(); s0.status = "error"
                s0.output += (
                    f"\n⏱ Video length: {_duration_label(duration)} — stopped, over "
                    f"{_duration_label(effective_limit)} Shorts limit (incl. {duration_note}). Not a Short."
                )
                job.status = "error"
                job.end_time = time.time()
                _save_meta(job)
                return
            s0.output += (
                f"\n⏱ Video length: {_duration_label(duration)} "
                f"(limit {_duration_label(effective_limit)} incl. {duration_note})"
            )
            current_video = out_path
            job.files["no_silence"] = out_path
        else:
            s0.output += "🔇 Remove silence disabled — original timing kept"

        # ── Volume normalization (optional, modal-aware) ──
        if job.do_normalize_volume:
            audio_out = str(d / f"{stem}_volume_normalized.mp4")
            norm_cmd = [_sound(), "normalize-volume", "apply", current_video, "--output", audio_out]
            if job.use_modal:
                norm_cmd.append("--modal")
            norm_proc = await asyncio.create_subprocess_exec(
                *norm_cmd,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=_job_env(job),
            )
            set_active_proc(norm_proc)
            try:
                await norm_proc.communicate()
            finally:
                clear_active_proc()
            if _abort_if_stopped(job, s0):
                return
            if norm_proc.returncode == 0:
                current_video = audio_out
                job.files["audio"] = audio_out
                s0.output += "\n🔊 Normalized"

        # ── Audio analysis (modal-aware) ──
        if Path(current_video).exists():

            if job.do_charisma:
                charisma_cmd = [_sound(), "charisma", current_video, "--format", "json"]
                if job.use_modal:
                    charisma_cmd.append("--modal")
                charisma_proc = await asyncio.create_subprocess_exec(
                    *charisma_cmd,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    env=_job_env(job),
                )
                set_active_proc(charisma_proc)
                try:
                    charisma_stdout, _ = await charisma_proc.communicate()
                finally:
                    clear_active_proc()
                if _abort_if_stopped(job, s0):
                    return
                if charisma_proc.returncode == 0:
                    try:
                        char_data = json.loads(charisma_stdout)
                        score = char_data.get("charisma_score", "?")
                        notes = char_data.get("notes", "")
                        tip = notes.replace('"', '&quot;')
                        job.files["charisma_score"] = str(score)
                        job.files["charisma_notes"] = notes
                        s0.output += f'🎙 Charisma: <span title="{tip}" style="cursor:help;border-bottom:1px dotted var(--dim);">{score}</span>'
                    except (json.JSONDecodeError, ValueError, TypeError):
                        s0.output += "🎙 Charisma: failed"
                else:
                    s0.output += "🎙 Charisma: failed"

            measure_cmd = [_sound(), "normalize-volume", "measure", current_video, "--format", "json"]
            if job.use_modal:
                measure_cmd.append("--modal")
            measure_proc = await asyncio.create_subprocess_exec(
                *measure_cmd,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=_job_env(job),
            )
            set_active_proc(measure_proc)
            try:
                measure_stdout, _ = await measure_proc.communicate()
            finally:
                clear_active_proc()
            if _abort_if_stopped(job, s0):
                return
            if measure_proc.returncode == 0:
                try:
                    vol_data = json.loads(measure_stdout)
                    mean_vol = vol_data.get("mean_volume_db", "?")
                    s0.output += f"\n🔊 Volume: {mean_vol} dB"
                except (json.JSONDecodeError, ValueError, TypeError):
                    s0.output += "\n🔊 Volume: failed"
            else:
                s0.output += "\n🔊 Volume: failed"

        s0.end_time = time.time(); s0.status = "done"; s0.progress = 100
        _save_meta(job)
    else:
        nv = job.files.get("no_silence", "")
        if nv and Path(nv).exists():
            current_video = nv
        elif job.files.get("cut", "") and Path(job.files["cut"]).exists():
            current_video = job.files["cut"]

    ass_path = str(d / f"{stem}.ass")
    txt_path = str(d / f"{stem}_transcript.txt")

    skip_transcript = job.transcript_mode == "none"

    if from_step <= 1 and not skip_transcript:
        s1 = job.steps[1]
        s1.start_time = time.time()
        s1.status = "running"
        s1.progress = 0.0

        cmd = [
            _video(), "extract-transcript", current_video,
            "-o", ass_path, "-l", job.language, "-m", job.model, "--format", "ass",
        ]
        if job.use_modal:
            cmd.append("--modal")
        if job.transcript_mode == "groq":
            cmd.append("--use-groq")
        elif job.transcript_mode == "tinyasr":
            cmd.extend(["--engine", "tinyasr"])
        if await _run_tracked(job, s1, *cmd):
            return
        s1.end_time = time.time()
        elapsed_s = round(s1.end_time - s1.start_time, 1)
        mode_label = "modal" if job.use_modal else "local"
        plain = _ass_to_plain_text(ass_path)
        s1.output = f"Done in {elapsed_s}s [{mode_label} mode]\n\nTranscript:\n{plain}"
        s1.status = "done"; s1.progress = 100
        with open(txt_path, "w", encoding="utf-8") as _f:
            _f.write(plain)
        job.files["transcript"] = ass_path
        job.files["transcript_txt"] = txt_path
        job.transcript_text = plain
        _save_meta(job)
    else:
        if skip_transcript and from_step <= 1:
            s1 = job.steps[1]
            s1.status = "skipped"
            s1.output = "Skipped (no transcript selected)"
            _save_meta(job)
        ass_path = job.files.get("transcript") or ass_path
        txt_path = job.files.get("transcript_txt") or txt_path
        if not Path(txt_path).exists() and Path(ass_path).exists():
            plain = _ass_to_plain_text(ass_path)
            with open(txt_path, "w", encoding="utf-8") as _f:
                _f.write(plain)

    if from_step <= 2:
        s2 = job.steps[2]
        if job.do_burn_subtitles and not skip_transcript:
            s2.start_time = time.time()
            s2.status = "running"
            out_path = str(d / f"{stem}_subtitled.mp4")
            cmd = [
                _video(), "burn-subtitles", current_video, ass_path,
                "-o", out_path, "--position", job.subtitle_position,
            ]
            if job.use_modal:
                cmd.append("--modal")
            if await _run_tracked(job, s2, *cmd):
                return
            s2.end_time = time.time(); s2.status = "done"; s2.progress = 100
            current_video = out_path
            job.files["subtitled"] = out_path
        else:
            if skip_transcript:
                s2.output = "Skipped (no transcript selected)"
            else:
                s2.output = "Skipped (subtitles disabled)"
            s2.status = "skipped"
        _save_meta(job)
    else:
        # Prefer the already-renamed final video (set by step 3), then subtitled, then no_silence
        for _key in ("final_video", "subtitled", "no_silence"):
            _v = job.files.get(_key, "")
            if _v and Path(_v).exists():
                current_video = _v
                break

    if not (job.files.get("final_video") and Path(job.files["final_video"]).exists()):
        job.files["final_video"] = current_video
    await _run_llm_and_upload(job, txt_path, current_video, from_step)


async def _run_llm_and_upload(job: Job, transcript_path: str, final_video: str, from_step: int = 3) -> None:
    pub_cfg = _load_publish_cfg(getattr(job, "profile", None))

    if from_step <= 3:
        s3 = job.steps[3]
        s3.start_time = time.time()
        s3.status = "running"

        if job.title_override:
            title_out = job.title_override
            s3.output = f"Manual title: {title_out}"
        else:
            if await _run_tracked(job, s3, _pr(), "apply", job.prompt_title, f"transcript=@{transcript_path}"):
                return
            title_out = (s3.output or "").strip()

            # Sanity check: YouTube titles must be < 100 chars. LLMs sometimes
            # return a whole sentence/explanation; recover the real title if it
            # was wrapped in quotes, otherwise fail loudly.
            if len(title_out) > 99:
                recovered = None
                for q in ('"', "'"):
                    last = title_out.rfind(q)
                    if last > 0:
                        prev = title_out.rfind(q, 0, last)
                        if prev >= 0 and prev < last:
                            cand = title_out[prev + 1:last].strip()
                            if cand:
                                recovered = cand
                                break
                if recovered:
                    title_out = recovered
                else:
                    s3.end_time = time.time()
                    s3.status = "error"
                    job.status = "error"
                    s3.output = (s3.output or "") + "\\n\\n⚠ Title too long (>99 chars) and no quoted title found in LLM response."
                    _save_meta(job)
                    return

        proc = await asyncio.create_subprocess_exec(
            _pr(), "apply", job.prompt_summary, f"transcript=@{transcript_path}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_job_env(job),
        )
        set_active_proc(proc)
        try:
            async def _stream(stream, prefix):
                while True:
                    line = await stream.readline()
                    if not line: break
                    text = line.decode(errors="replace").rstrip()
                    if text:
                        if s3.output: s3.output += "\n"
                        s3.output += f"{prefix}{text}"

            await asyncio.gather(
                _stream(proc.stdout, ""),
                _stream(proc.stderr, "[err] "),
                proc.wait(),
            )
        finally:
            clear_active_proc()
        if _abort_if_stopped(job, s3):
            return
        if proc.returncode:
            s3.end_time = time.time(); s3.status = "error"; job.status = "error"; _save_meta(job); return

        raw_description = (s3.output or "").strip()
        signature = pub_cfg.get("signature", "").strip()
        job.title = title_out.strip()
        job.description_raw = raw_description
        # The profile's pub message opens the description, before the prefix,
        # only when this item asked for publicity.
        job.description = compose_description(
            job_pub_message(job, pub_cfg),
            job.description_prefix,
            job.source_urls,
            raw_description,
            signature,
        )

        # Optional content check — non-blocking, just a warning
        if job.prompt_check:
            try:
                chk_proc = await asyncio.create_subprocess_exec(
                    _pr(), "apply", job.prompt_check, f"transcript=@{transcript_path}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_job_env(job),
                )
                set_active_proc(chk_proc)
                try:
                    chk_stdout, _ = await chk_proc.communicate()
                finally:
                    clear_active_proc()
                if _abort_if_stopped(job, s3):
                    return
                if chk_proc.returncode == 0:
                    job.check_result = chk_stdout.decode(errors="replace").strip()
            except Exception:
                pass

        safe_name = _sanitize_filename(job.title)
        ext = Path(final_video).suffix or ".mp4"
        renamed_path = str(Path(final_video).parent / f"{safe_name}{ext}")
        if Path(final_video).resolve() != Path(renamed_path).resolve():
            if not Path(renamed_path).exists():
                os.rename(final_video, renamed_path)
            final_video = renamed_path
            job.files["final_video"] = final_video

        # Content file, before the outro is concatenated. A later upload probe
        # must not replace this with the signature-appended length.
        await _ensure_trimmed_duration(job, final_video)

        # ── Append ad and/or signature video (optional, modal-aware) ──
        ad_path = ""
        ad_placement = DEFAULT_AD_PLACEMENT
        if getattr(job, "do_add_pub", False):
            ad_path = resolve_ad_video(
                pub_cfg, str(getattr(job, "ad_video", "") or "")
            )
            try:
                ad_placement = normalize_ad_placement(
                    getattr(job, "ad_placement", "")
                    or pub_cfg.get("short_ad_placement")
                    or DEFAULT_AD_PLACEMENT
                )
            except ValueError:
                ad_placement = DEFAULT_AD_PLACEMENT
            if ad_path:
                ad_obj = Path(ad_path).expanduser()
                if not ad_obj.exists():
                    # FAIL LOUDLY: Advertise is on but the selected ad is gone.
                    s3.end_time = time.time(); s3.status = "error"
                    s3.output += f"\n[error] Ad video not found: {ad_obj}"
                    job.status = "error"; _save_meta(job); return
                ad_path = str(ad_obj)
        sig_path_value = ""
        if job.do_add_signature:
            sig_path = pub_cfg.get("signature_video_path", "").strip()
            if sig_path:
                sig_path_obj = Path(sig_path).expanduser()
                if not sig_path_obj.exists():
                    # FAIL LOUDLY: a signature path is configured but missing
                    s3.end_time = time.time(); s3.status = "error"
                    s3.output += f"\n[error] Signature video not found: {sig_path_obj}"
                    job.status = "error"; _save_meta(job); return
                sig_path_value = str(sig_path_obj)
        want_ad = bool(ad_path)
        want_sig = bool(sig_path_value)
        concat_out = str(Path(final_video).parent / f"{safe_name}{ext}")
        already_done = (want_ad or want_sig) and (
            (not want_ad or str(job.files.get("ad_appended") or "") == "1")
            and (not want_sig or str(job.files.get("signature_appended") or "") == "1")
        )
        if already_done:
            stored_final = str(job.files.get("final_video") or "")
            if stored_final and Path(stored_final).exists():
                final_video = stored_final
        elif want_ad or want_sig:
            no_sig_path = str(Path(final_video).parent / f"no_signature_{safe_name}{ext}")
            if Path(final_video).resolve() != Path(no_sig_path).resolve():
                if not Path(no_sig_path).exists():
                    os.rename(final_video, no_sig_path)
            job.files["no_signature"] = no_sig_path
            content_path = no_sig_path if Path(no_sig_path).exists() else final_video
            inputs: list[str] = []
            if ad_placement == "first":
                if want_ad:
                    inputs.append(ad_path)
                inputs.append(content_path)
                if want_sig:
                    inputs.append(sig_path_value)
            else:
                inputs.append(content_path)
                if want_ad:
                    inputs.append(ad_path)
                if want_sig:
                    inputs.append(sig_path_value)
            concat_cmd = [_video(), "concat", *inputs, "-o", concat_out]
            if job.use_modal:
                concat_cmd.append("--modal")
            if await _run_tracked(job, s3, *concat_cmd):
                return
            final_video = concat_out
            job.files["final_video"] = final_video
            if want_ad:
                job.files["ad_appended"] = "1"
                if ad_placement == "first":
                    s3.output += "\n✅ Ad video prepended"
                else:
                    s3.output += "\n✅ Ad video added before signature"
            if want_sig:
                job.files["signature_appended"] = "1"
                s3.output += "\n✅ Signature video appended"
            # else: do_add_signature=True but no path configured → silent no-op

        transcript_text = job.transcript_text
        if not transcript_text and transcript_path and Path(transcript_path).exists():
            try:
                transcript_text = Path(transcript_path).read_text(encoding="utf-8")
            except Exception:
                transcript_text = "(transcript unavailable)"
        elif not transcript_text:
            transcript_text = "(transcript unavailable)"

        check_line = ""
        if job.check_result is not None:
            if job.check_result.strip().rstrip(".!").strip().upper() == "OK":
                check_line = "\n\n✅ Check: OK"
            else:
                check_line = f"\n\n⚠ Check: {job.check_result}"

        processed_duration = await _record_processed_duration(job, final_video)
        s3.output = (
            f"Title: {job.title}\n\n"
            f"Description:\n{job.description}\n\n"
            f"Transcript:\n{transcript_text}"
            + check_line
            + f"\n\n⏱ Processed duration: {_duration_label(processed_duration)}"
        )
        s3.end_time = time.time(); s3.status = "done"
        _save_meta(job)
    else:
        if job.steps[3].status == "pending":
            job.steps[3].status = "skipped"
        # Resume/re-upload at the upload step: recompose from the raw LLM body
        # so the current profile's ad message (once, at the top) and signature
        # are applied instead of re-uploading an old/duplicated stored text.
        if str(getattr(job, "description_raw", "") or "").strip():
            job.description = compose_description(
                job_pub_message(job, pub_cfg),
                job.description_prefix,
                job.source_urls,
                job.description_raw,
                pub_cfg.get("signature", "").strip(),
            )

    # Step 3 may have been skipped (resume / re-upload). Still record the
    # pre-signature length when the trimmed file is still on disk.
    await _ensure_trimmed_duration(job, final_video)
    if from_step > 3 and job.trimmed_duration_seconds is not None:
        _save_meta(job)

    if from_step > 4:
        # Upload already done — skip it, preserve existing status from meta
        if job.steps[4].status == "pending":
            job.steps[4].status = "skipped"
    elif job.skip_upload:
        job.steps[4].status = "skipped"
        if job.upload_duration_seconds is None:
            await _record_processed_duration(job, final_video)
        _save_meta(job)
    else:
        s4 = job.steps[4]
        s4.start_time = time.time()
        s4.status = "running"
        if not (job.title or "").strip():
            s4.end_time = time.time()
            s4.status = "error"
            s4.output = (
                "⚠ Upload blocked: the generated video title is empty.\n"
                "The title prompt produced no output. Check the title prompt "
                f"('{job.prompt_title}') and retry (resume from step 3)."
            )
            job.status = "error"
            job.end_time = time.time()
            _save_meta(job)
            return
        # Always re-probe the actual upload file with ffprobe (same probe as
        # step 0): a retried job may carry a stale duration measured on the
        # original source before silence removal.
        final_duration = await _get_video_duration(final_video)
        if not _positive_duration(final_duration):
            s4.end_time = time.time()
            s4.status = "error"
            s4.output = (
                "Upload blocked: could not measure the video duration, "
                "so it cannot be checked against the 3:00 Shorts limit."
            )
            job.status = "error"
            job.end_time = time.time()
            _save_meta(job)
            return
        job.upload_duration_seconds = final_duration
        set_item_upload_duration(job.source, final_duration)
        _save_meta(job)
        s4.output += f"⏱ Uploading video (duration {_duration_label(final_duration)})\n"
        if final_duration > SHORTS_MAX_SECONDS:
            s4.end_time = time.time()
            s4.status = "error"
            src_duration = await _get_video_duration(job.source)
            s4.output = (
                f"Upload blocked: video duration {final_duration:.0f}s exceeds "
                f"the {SHORTS_MAX_SECONDS:.0f}s Shorts limit "
                f"(source {src_duration:.0f}s → upload file {Path(final_video).name})."
            )
            job.status = "error"
            job.end_time = time.time()
            _save_meta(job)
            return
        category = str(pub_cfg.get("default_category", "") or "").strip()
        category_flag = ["--category", category] if category else []
        rc, url_out = await _run(
            job, s4, _yt(), "upload", final_video,
            "--title", job.title,
            "--description", job.description,
            "--privacy", job.privacy,
            *category_flag,
        )
        if _finish_step(job, s4, rc):
            return

        s4.end_time = time.time(); s4.status = "done"
        watch_url = url_out.strip()
        video_id = _extract_video_id(watch_url)
        if video_id:
            job.video_url = f"https://www.youtube.com/shorts/{video_id}"
            job.studio_url = f"https://studio.youtube.com/video/{video_id}/edit"
        else:
            job.video_url = watch_url
            job.studio_url = ""
        _save_meta(job)
        await _maybe_add_to_corpus(job, video_id, s4)
        await _maybe_post_pinned_comment(job, video_id, s4)
        await _maybe_send_telegram_alert(job, video_id, s4)
        # Keep an existing pool row in sync when the upload was launched outside
        # the pool worker (re-upload to another channel).
        set_item_upload_result(
            job.source,
            profile=getattr(job, "profile", "") or "",
            video_url=job.video_url,
            studio_url=job.studio_url,
            title=job.title,
        )

    if not job.do_ignore_post_publish:
        await _run_post_publish_step(job, final_video)
    else:
        job.steps[5].status = "skipped"
        job.steps[6].status = "skipped"
        job.status = "done"
        job.end_time = time.time()
        _save_meta(job)


async def _run_post_publish_step(job: Job, final_video: str) -> None:
    """Run step 5 (post-publish script). Sets job.status='error' on failure."""
    if job.do_ignore_post_publish:
        job.steps[5].status = "skipped"
        job.status = "done"
        job.end_time = time.time()
        _save_meta(job)
        return
    pub_cfg = _load_publish_cfg(getattr(job, "profile", None))
    s5 = job.steps[5]
    s5.start_time = time.time()
    s5.status = "running"
    s5.output = ""

    post_script = pub_cfg.get("post_publish_script", "").strip()
    if post_script:
        script_path = Path(post_script)
        print(f"[post-publish] Running: bash {script_path}", flush=True)
        if script_path.is_file():
            try:
                final_for_script = job.files.get("final_video", final_video)
                proc = await asyncio.create_subprocess_exec(
                    "bash", str(script_path), final_for_script,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_job_env(job),
                )
                set_active_proc(proc)

                async def _stream(stream, prefix):
                    while True:
                        line = await stream.readline()
                        if not line: break
                        text = line.decode(errors="replace").rstrip()
                        if text:
                            print(f"[post-publish]{prefix} {text}", flush=True)
                            if s5.output: s5.output += "\n"
                            s5.output += f"{prefix}{text}"

                await asyncio.gather(
                    _stream(proc.stdout, ""),
                    _stream(proc.stderr, "[err]"),
                    proc.wait(),
                )
                clear_active_proc()
                if _abort_if_stopped(job, s5):
                    return
                rc = proc.returncode
                s5.status = "done" if rc == 0 else "error"
                if rc != 0:
                    print(f"[post-publish] Script exited with code {rc}", flush=True)
                    job.status = "error"
                else:
                    print("[post-publish] Done.", flush=True)
            except Exception as exc:
                print(f"[post-publish] Exception: {exc}", flush=True)
                s5.output = str(exc)
                s5.status = "error"
                job.status = "error"
        else:
            msg = f"Script not found: {post_script}"
            print(f"[post-publish] {msg}", flush=True)
            s5.output = msg
            s5.status = "error"
            job.status = "error"
    else:
        print("[post-publish] No script configured — skipped.", flush=True)
        s5.status = "skipped"

    s5.end_time = time.time()
    if job.steps[6].status == "pending":
        # Run transcript script is manual-only — never auto-started by the pipeline.
        job.steps[6].status = "skipped"
    if job.status != "error":
        job.status = "done"
        job.end_time = time.time()
    _save_meta(job)


async def _run_transcript_script(job: Job, transcript_path: str) -> None:
    """Run step 6 (transcript script). Only triggered manually — never auto-started."""
    if job.do_ignore_post_publish:
        job.steps[6].status = "skipped"
        job.status = "done"
        job.end_time = time.time()
        _save_meta(job)
        return
    pub_cfg = _load_publish_cfg(getattr(job, "profile", None))
    s6 = job.steps[6]
    s6.start_time = time.time()
    s6.status = "running"
    s6.output = ""

    script = pub_cfg.get("transcript_script", "").strip()
    if script:
        script_path = Path(script)
        print(f"[transcript-script] Running: bash {script_path}", flush=True)
        if script_path.is_file():
            try:
                proc = await asyncio.create_subprocess_exec(
                    "bash", str(script_path), transcript_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_job_env(job),
                )
                set_active_proc(proc)

                async def _stream(stream, prefix):
                    while True:
                        line = await stream.readline()
                        if not line:
                            break
                        text = line.decode(errors="replace").rstrip()
                        if text:
                            print(f"[transcript-script]{prefix} {text}", flush=True)
                            if s6.output:
                                s6.output += "\n"
                            s6.output += f"{prefix}{text}"

                await asyncio.gather(
                    _stream(proc.stdout, ""),
                    _stream(proc.stderr, "[err]"),
                    proc.wait(),
                )
                clear_active_proc()
                if _abort_if_stopped(job, s6):
                    return
                rc = proc.returncode
                s6.status = "done" if rc == 0 else "error"
                if rc != 0:
                    print(f"[transcript-script] Script exited with code {rc}", flush=True)
                    job.status = "error"
                else:
                    print("[transcript-script] Done.", flush=True)
            except Exception as exc:
                print(f"[transcript-script] Exception: {exc}", flush=True)
                s6.output = str(exc)
                s6.status = "error"
                job.status = "error"
        else:
            msg = f"Script not found: {script}"
            print(f"[transcript-script] {msg}", flush=True)
            s6.output = msg
            s6.status = "error"
            job.status = "error"
    else:
        print("[transcript-script] No script configured — skipped.", flush=True)
        s6.status = "skipped"

    s6.end_time = time.time()
    if job.status != "error":
        job.status = "done"
        job.end_time = time.time()
    _save_meta(job)
