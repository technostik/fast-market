from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from .models import Job, DEFAULT_VIDEO_SOURCE_PATH, RHYTHM_PARAM_FLAGS
from .utils import (
    _load_publish_cfg,
    _load_meta,
    _save_meta,
    _yt,
    _message,
    _pr,
    _video,
    _sound,
    _image,
    _stem,
    _latest_thumbnail,
    _ass_to_plain_text,
    _sanitize_filename,
    _run,
    _run_capture,
    _extract_video_id,
    _parse_timestamp,
    _get_video_duration,
    _job_env,
)
from ..video_corpus import maybe_add_to_corpus
from common.webux.transcripts import find_transcript
from common.webux.telegram_targets import (
    DEFAULT_LONG_ALERT_TEMPLATE,
    render_alert,
)
from .state import set_active_job, clear_active_job, set_active_proc, clear_active_proc


async def _run_job_safely(coro, job: Job) -> None:
    """Await a pipeline coroutine, turning any unhandled exception into a
    persisted job/step error instead of letting it vanish silently."""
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


def _abort_if_stopped(job: Job, step) -> bool:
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
    rc, _ = await _run(job, step, *cmd)
    return _finish_step(job, step, rc)


def _compose_description(prefix: str, source_urls: list[str], body: str, signature: str) -> str:
    """Assemble the YouTube description: prefix, sources, body, signature.

    ``body`` is the LLM summary on a normal run and the manual description
    when one was supplied — an empty body block is omitted entirely.
    """
    parts = []
    if (prefix or "").strip():
        parts.append(prefix.strip())
    if source_urls:
        parts.append("Sources:\n" + "\n".join(f"- {u}" for u in source_urls))
    if (body or "").strip():
        parts.append(body.strip())
    if (signature or "").strip():
        parts.append(signature.strip())
    return "\n\n".join(parts)


def _pinned_comment_cfg(job: Job, pub_cfg: dict) -> tuple[bool, str]:
    """Resolve pinned-comment setting: per-job override wins, else config default.

    ``do_pinned_comment`` is tri-state: ``None`` means "follow the profile's
    config" (job created outside the run form), while an explicit ``False``
    disables the comment even when the config enables it.
    """
    text = (getattr(job, "pinned_comment_text", "") or "").strip()
    choice = getattr(job, "do_pinned_comment", None)
    enabled = bool(pub_cfg.get("long_pinned_comment_enabled", False)) if choice is None else bool(choice)
    if not text:
        text = str(pub_cfg.get("long_pinned_comment_text", "") or "").strip()
    return enabled, text


def _telegram_alert_cfg(job: Job, pub_cfg: dict) -> tuple[bool, str]:
    """Resolve the Telegram alert setting: per-job override wins, else config."""
    choice = getattr(job, "do_telegram_alert", None)
    enabled = (
        bool(pub_cfg.get("long_telegram_alert_enabled", False))
        if choice is None
        else bool(choice)
    )
    target = str(pub_cfg.get("telegram_alert_target", "") or "").strip()
    return enabled, target


async def _maybe_send_telegram_alert(job: Job, video_id: str, step) -> None:
    """Send a Telegram alert for the uploaded long video (warn-only)."""
    if getattr(job, "skip_upload", False):
        return
    if not video_id:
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

    video_url = job.video_url or f"https://www.youtube.com/watch?v={video_id}"
    text = render_alert(
        pub_cfg.get("long_telegram_alert_template", ""),
        default=DEFAULT_LONG_ALERT_TEMPLATE,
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


async def _maybe_add_to_corpus(job: Job, video_id: str, step, final_video: str) -> None:
    """Index the uploaded video in the corpus (warn-only, never fails the job)."""
    if (
        not getattr(job, "do_add_to_corpus", True)
        or getattr(job, "skip_upload", False)
        or not video_id
    ):
        return
    duration = await _get_video_duration(final_video) if final_video else 0.0
    await maybe_add_to_corpus(
        job,
        video_id,
        step,
        env=_job_env(job),
        duration=duration,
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
        from .utils import _job_env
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
            err = (stdout or b"").decode(errors="replace").strip() or (stderr or b"").decode(errors="replace").strip()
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


async def _generate_image_prompt(job: Job, transcript_path: str, pub_cfg: dict) -> str:
    """Build the text prompt for thumbnail image generation. Uses the
    configured thumbnail prompt applied to the transcript; falls back to the
    same image-prompt template storyboard uses; finally falls back to the
    video title."""
    name = pub_cfg.get("default_thumbnail_prompt", "").strip() or "youtube-thumbnail"
    if name and transcript_path and Path(transcript_path).exists():
        # ``guideline=`` keeps ``youtube-thumbnail`` resolvable (it declares
        # {guideline}); the pipeline never has a user brief, so it stays empty.
        rc, out = await _run(
            job, None, _pr(), "apply", name,
            f"transcript=@{transcript_path}", "guideline=",
        )
        if rc == 0 and out.strip():
            return out.strip()
    if transcript_path and Path(transcript_path).exists():
        sb_prompt = await _generate_from_storyboard_prompt(transcript_path)
        if sb_prompt.strip():
            return sb_prompt.strip()
    return job.title or "video thumbnail"


async def _generate_from_storyboard_prompt(transcript_path: str) -> str:
    """Fallback: reuse storyboard's scene_image_prompt template to craft the
    image prompt from the transcript."""
    try:
        from webux.storyboard.config import load_storyboard_config
    except Exception:
        return ""
    try:
        sb = load_storyboard_config()
        template = sb.get("prompts", {}).get("scene_image_prompt", "")
        if not template:
            return ""
        subs = {
            "lang": sb.get("language", "en"),
            "chapter_range": sb.get("chapter_range", "2–5"),
            "scene_range": sb.get("scene_range", "2–5"),
            "scene_duration": sb.get("scene_duration", "15–45 seconds"),
            "narrative_style": sb.get("narrative_style", "documentary narration"),
            "image_style": sb.get("image_style", "cinematic, dramatic lighting"),
        }
        for k, v in subs.items():
            template = template.replace(f"{{{k}}}", str(v))
        # Escape remaining braces (prompt CLI uses {var}) then expose {content}.
        prompt_text = template.replace("{", "{{").replace("}", "}}") + "{content}"
        rc, out = await _run(job, None, _pr(), "apply", prompt_text, f"content=@{transcript_path}")
        if rc == 0 and out.strip():
            return out.strip()
    except Exception:
        return ""
    return ""


async def _generate_overlay_title(job: Job, transcript_path: str, pub_cfg: dict) -> str:
    """Build the overlay text for the thumbnail. Uses the configured overlay
    prompt applied to the transcript, defaulting to ``youtube-thumbnail-title``
    (same seed as the long-publish Config picker)."""
    name = pub_cfg.get("default_thumbnail_overlay_prompt", "").strip() or "youtube-thumbnail-title"
    if name and transcript_path and Path(transcript_path).exists():
        rc, out = await _run(job, None, _pr(), "apply", name, f"transcript=@{transcript_path}")
        if rc == 0 and out.strip():
            return out.strip()
    return ""


async def _run_pipeline_core(job: Job, from_step: int) -> None:
    stem = _stem(job.source)
    pub_cfg = _load_publish_cfg(getattr(job, "profile", None))
    d = Path(pub_cfg.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH)).expanduser().resolve()

    # A previous run may have left a transcript behind (meta log + ASS, or a
    # sidecar). Seed the job so find_transcript() can reuse it, without
    # overwriting anything this job already produced.
    if not job.files.get("transcript_txt") and not job.transcript_text:
        previous = _load_meta(job.source)
        prev_files = previous.get("files") or {}
        for key in ("transcript_txt", "transcript"):
            value = str(prev_files.get(key) or "").strip()
            if value and Path(value).exists():
                job.files.setdefault(key, value)
        if previous.get("transcript_text"):
            job.transcript_text = str(previous["transcript_text"])

    for i in range(from_step):
        if job.steps[i].status == "pending":
            job.steps[i].status = "skipped"

    current_video = job.source

    # ── Step 0: Cut tail + remove silence + normalize (modal-aware) ──────────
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
            # One-time cut done — clear the field so a later retry won't re-cut.
            job.cut_time = ""
            _save_meta(job)
        elif job.files.get("cut", "") and Path(job.files["cut"]).exists():
            # Re-entering step 0 after a prior cut already ran: reuse the
            # existing cut file instead of the untouched original.
            current_video = job.files["cut"]

        if getattr(job, "rhythm_silence", False):
            # Transcript-first mode: the rhythm cut (on the original audio)
            # and the volume normalization both happen in step 1, so this
            # step only records the deferred work.
            s0.output = "Rhythm mode: silence cut + normalize moved to step 1 (transcript first)"
            s0.end_time = time.time(); s0.status = "done"; s0.progress = 100
            _save_meta(job)
        else:
            if job.do_remove_silence:
                out_path = str(d / f"{stem}_nosilence.mp4")
                cmd = [_video(), "remove-silence", current_video, "-o", out_path]
                if job.use_modal:
                    cmd.append("--modal")
                if await _run_tracked(job, s0, *cmd):
                    return
                current_video = out_path
                job.files["no_silence"] = out_path

            if job.do_normalize_volume and Path(current_video).exists():
                audio_out = str(d / f"{stem}_volume_normalized.mp4")
                norm_cmd = [_sound(), "normalize-volume", "apply", current_video, "--output", audio_out]
                if job.use_modal:
                    norm_cmd.append("--modal")
                if await _run_tracked(job, s0, *norm_cmd):
                    return
                current_video = audio_out
                job.files["audio"] = audio_out
                s0.output += "\n🔊 Normalized"

            s0.end_time = time.time(); s0.status = "done"; s0.progress = 100
            _save_meta(job)
    else:
        av = job.files.get("audio", "")
        if av and Path(av).exists():
            current_video = av
        else:
            nv = job.files.get("no_silence", "")
            if nv and Path(nv).exists():
                current_video = nv
            else:
                cut = job.files.get("cut", "")
                if cut and Path(cut).exists():
                    current_video = cut

    ass_path = str(d / f"{stem}.ass")
    txt_path = str(d / f"{stem}_transcript.txt")
    skip_transcript = job.transcript_mode == "none"
    # Manual mode: a forced title needs no transcript at all, so the Whisper
    # pass is skipped. Rhythm mode cuts with the word-level transcript, so it
    # keeps step 1 (the API rejects that combination; this is a guard only).
    manual_title = (job.title_override or "").strip()
    manual_mode = bool(manual_title) and not getattr(job, "rhythm_silence", False)

    # ── Step 1: Extract transcript (modal-aware) ──────────────────────────────
    if from_step <= 1 and not skip_transcript and not manual_mode:
        s1 = job.steps[1]
        s1.start_time = time.time()
        s1.status = "running"
        s1.progress = 0.0

        rhythm_note = ""
        if getattr(job, "rhythm_silence", False):
            # Transcript-first mode (local-only): word-level JSON transcript
            # of the current video, then a rhythm-aware cut on that same
            # file, then volume normalization of the cut. The ASS transcript
            # below is regenerated from the final clip so downstream steps
            # always describe the video that continues through the pipeline.
            json_path = str(d / f"{stem}_transcript.json")
            json_cmd = [
                _video(), "extract-transcript", current_video,
                "-o", json_path, "-l", job.language, "-m", job.model, "--format", "json",
            ]
            if job.transcript_mode == "groq":
                json_cmd.append("--use-groq")
            elif job.transcript_mode == "tinyasr":
                json_cmd.extend(["--engine", "tinyasr"])
            if await _run_tracked(job, s1, *json_cmd):
                return
            job.files["transcript_json"] = json_path
            rhythm_note = "🎵 Word-level transcript ready"

            if job.do_remove_silence:
                out_path = str(d / f"{stem}_nosilence.mp4")
                cut_cmd = [
                    _video(), "remove-silence", current_video,
                    "-o", out_path, "--use-transcript", json_path,
                ]
                for key, flag in RHYTHM_PARAM_FLAGS.items():
                    value = getattr(job, "rhythm_params", {}).get(key)
                    if value is not None:
                        cut_cmd += [flag, str(value)]
                if await _run_tracked(job, s1, *cut_cmd):
                    return
                current_video = out_path
                job.files["no_silence"] = out_path
                rhythm_note += "\n🎵 Rhythm cut applied"

            if job.do_normalize_volume and Path(current_video).exists():
                audio_out = str(d / f"{stem}_volume_normalized.mp4")
                norm_cmd = [_sound(), "normalize-volume", "apply", current_video, "--output", audio_out]
                if await _run_tracked(job, s1, *norm_cmd):
                    return
                current_video = audio_out
                job.files["audio"] = audio_out
                rhythm_note += "\n🔊 Normalized"

        reused = find_transcript(job.source, job.files, job.transcript_text)
        if reused is not None:
            # A transcript already exists for this video (earlier run, a
            # sidecar written by another pipeline, or the meta log). Reuse it
            # instead of paying for another Whisper pass.
            txt_path = str(reused.path)
            plain = reused.text
            s1.end_time = time.time()
            elapsed_s = round(s1.end_time - s1.start_time, 1)
            s1.output = (
                f"♻ Reused existing transcript ({reused.origin}, {elapsed_s}s)\n\n"
                f"Transcript:\n{plain}"
            )
            if rhythm_note:
                s1.output = f"{rhythm_note}\n{s1.output}"
            s1.status = "done"
            s1.progress = 100
            job.files["transcript_txt"] = txt_path
            ass_existing = job.files.get("transcript", "")
            if ass_existing and Path(ass_existing).exists():
                job.files["transcript"] = ass_existing
            job.transcript_text = plain
            _save_meta(job)
        else:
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
            if rhythm_note:
                s1.output = f"{rhythm_note}\n{s1.output}"
            s1.status = "done"
            s1.progress = 100
            with open(txt_path, "w", encoding="utf-8") as _f:
                _f.write(plain)
            job.files["transcript"] = ass_path
            job.files["transcript_txt"] = txt_path
            job.transcript_text = plain
            _save_meta(job)
    else:
        if (skip_transcript or manual_mode) and from_step <= 1:
            s1 = job.steps[1]
            s1.status = "skipped"
            s1.output = (
                "Skipped (manual title — no Whisper pass)"
                if manual_mode else "Skipped (no transcript selected)"
            )
            _save_meta(job)
        ass_path = job.files.get("transcript") or ass_path
        txt_path = job.files.get("transcript_txt") or txt_path
        if not Path(txt_path).exists() and Path(ass_path).exists():
            plain = _ass_to_plain_text(ass_path)
            with open(txt_path, "w", encoding="utf-8") as _f:
                _f.write(plain)

    # ── Step 2: Generate title & description ───────────────────────────────────
    if from_step <= 2:
        s2 = job.steps[2]
        s2.start_time = time.time()
        s2.status = "running"

        manual_desc = (job.description_override or "").strip()

        if manual_title:
            # Manual mode: no title LLM call at all.
            title_out = manual_title
            s2.output = f"✍ Manual title (no LLM): {manual_title}"
        elif await _run_tracked(job, s2, _pr(), "apply", job.prompt_title, f"transcript=@{txt_path}"):
            return
        else:
            title_out = (s2.output or "").strip()

        if manual_desc or manual_title:
            # Manual mode: no summary LLM call at all.
            raw_description = manual_desc
        else:
            from .utils import _job_env
            proc = await asyncio.create_subprocess_exec(
                _pr(), "apply", job.prompt_summary, f"transcript=@{txt_path}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_job_env(job),
            )
            set_active_proc(proc)
            try:
                async def _stream(stream, prefix):
                    buf = b""
                    while True:
                        chunk = await stream.read(4096)
                        if not chunk:
                            break
                        buf += chunk
                        while b"\n" in buf:
                            raw, buf = buf.split(b"\n", 1)
                            text = raw.decode(errors="replace").rstrip()
                            if text:
                                if s2.output:
                                    s2.output += "\n"
                                s2.output += f"{prefix}{text}"
                    if buf:
                        text = buf.decode(errors="replace").rstrip()
                        if text:
                            if s2.output:
                                s2.output += "\n"
                            s2.output += f"{prefix}{text}"

                await asyncio.gather(
                    _stream(proc.stdout, ""),
                    _stream(proc.stderr, "[err] "),
                    proc.wait(),
                )
            finally:
                clear_active_proc()
            if _abort_if_stopped(job, s2):
                return
            if proc.returncode:
                s2.end_time = time.time(); s2.status = "error"; job.status = "error"; _save_meta(job); return

            raw_description = (s2.output or "").strip()

        signature = pub_cfg.get("signature", "").strip()
        job.title = title_out.strip()
        job.description = _compose_description(
            job.description_prefix, job.source_urls, raw_description, signature
        )

        safe_name = _sanitize_filename(job.title)
        ext = Path(current_video).suffix or ".mp4"
        renamed_path = str(Path(current_video).parent / f"{safe_name}{ext}")
        if Path(current_video).resolve() != Path(renamed_path).resolve():
            if not Path(renamed_path).exists():
                os.rename(current_video, renamed_path)
            current_video = renamed_path
            job.files["final_video"] = current_video

        transcript_text = job.transcript_text
        if not transcript_text and txt_path and Path(txt_path).exists():
            try:
                transcript_text = Path(txt_path).read_text(encoding="utf-8")
            except Exception:
                transcript_text = "(transcript unavailable)"
        elif not transcript_text:
            transcript_text = (
                "(no transcript — manual title)" if manual_mode else "(transcript unavailable)"
            )

        s2.output = (
            ("✍ Manual title — no LLM calls\n\n" if manual_title else "")
            + f"Title: {job.title}\n\n"
            f"Description:\n{job.description}\n\n"
            f"Transcript:\n{transcript_text}"
        )
        s2.end_time = time.time(); s2.status = "done"
        _save_meta(job)
    else:
        job.steps[2].status = "skipped"
        if not job.files.get("final_video"):
            job.files["final_video"] = current_video
        fv = job.files.get("final_video", "")
        if fv and Path(fv).exists():
            current_video = fv

    # ── Step 3: Generate thumbnail image (optional) ────────────────────────────
    if from_step <= 3 and manual_title:
        # No transcript means no image prompt for the thumbnail generator.
        job.steps[3].status = "skipped"
        job.steps[3].output = (
            "Skipped (manual title — no transcript to build the image prompt; "
            "generate one in the YT Thumbnail tab)"
        )
        _save_meta(job)
    elif not job.do_generate_thumbnail:
        job.steps[3].status = "skipped"
        # Keep a thumbnail the user already composed in the YT Thumbnail tab.
        # The meta merge already preserves ``files.thumbnail``; when it is
        # missing (older runs, deleted sidecar) adopt the newest
        # ``<stem>_thumb_*`` sitting next to the video so it stays current
        # and pushable from that tab.
        if not job.files.get("thumbnail"):
            kept = str((_load_meta(job.source).get("files") or {}).get("thumbnail") or "")
            if not kept or not Path(kept).expanduser().exists():
                kept = _latest_thumbnail(job.source)
            if kept:
                job.files["thumbnail"] = kept
                job.files.setdefault("thumbnail_base", kept)
        note = ""
        if job.files.get("thumbnail"):
            note = f" — reusing {Path(job.files['thumbnail']).name}"
        job.steps[3].output = "Thumbnail generation disabled" + note
        _save_meta(job)
    elif from_step <= 3:
        s3 = job.steps[3]
        s3.start_time = time.time()
        s3.status = "running"

        if not job.title:
            s3.end_time = time.time(); s3.status = "error"
            s3.output = "[error] No title available to build thumbnail prompt"
            job.status = "error"; _save_meta(job); return

        image_prompt = await _generate_image_prompt(job, txt_path, pub_cfg)
        job.thumbnail_prompt = image_prompt
        overlay_title = job.thumbnail_overlay_title.strip() or await _generate_overlay_title(job, txt_path, pub_cfg)
        job.thumbnail_overlay_title = overlay_title
        # Persist both suggestions before the image call so the YT Thumbnail
        # tab can pick them up as a starting point even if generation fails.
        _save_meta(job)
        s3.output = (
            f"🎬 Suggested scene:\n{image_prompt}\n\n"
            f"🔤 Suggested overlay title: {overlay_title or '(none)'}"
        )

        thumb_engine = (job.thumbnail_engine or pub_cfg.get("thumbnail_engine", "")).strip()
        cmd = [_image(), "generate", image_prompt, "--size", "youtube", "-F", "json", "--output-dir", str(d)]
        if thumb_engine:
            cmd += ["--engine", thumb_engine]
        if overlay_title:
            cmd += ["--title", overlay_title]
        # Config-panel overlay (red on a tall black band, when that is what
        # was saved) applies even if the panel is closed.
        from .utils import append_overlay_flags, append_subtitle_flag, publish_overlay
        if overlay_title:
            cmd = append_subtitle_flag(cmd, job.thumbnail_overlay_subtitle)
        fg, bg, effect, size_pct, offset_text, offset_band, band_size = publish_overlay(pub_cfg)
        cmd = append_overlay_flags(cmd, fg, bg, effect, size_pct, offset_text, offset_band, band_size)

        rc, full_stdout = await _run_capture(s3, *cmd)
        if _finish_step(job, s3, rc):
            return

        thumb_path = ""
        thumb_base = ""
        try:
            # The JSON line may be wrapped in other stdout lines; extract it.
            start = full_stdout.find("{")
            end = full_stdout.rfind("}") + 1
            if start != -1 and end > start:
                data = json.loads(full_stdout[start:end])
                thumb_path = data.get("path", "")
                thumb_base = data.get("base_path", "")
        except (json.JSONDecodeError, ValueError, TypeError):
            thumb_path = ""
            thumb_base = ""
        if not thumb_path or not Path(thumb_path).exists():
            s3.end_time = time.time(); s3.status = "error"
            s3.output += "\n[error] Thumbnail image path not found in generator output"
            job.status = "error"; _save_meta(job); return

        job.files["thumbnail"] = thumb_path
        job.files["thumbnail_base"] = thumb_base or thumb_path
        s3.output += f"\n🖼 Thumbnail: {Path(thumb_path).name}"
        if thumb_base and Path(thumb_base).exists() and thumb_base != thumb_path:
            s3.output += f"\n🖼 Base (no overlay): {Path(thumb_base).name}"
        s3.end_time = time.time(); s3.status = "done"
        _save_meta(job)
    else:
        job.steps[3].status = "skipped"

    # ── Step 4: Append signature video (modal-aware) ───────────────────────────
    if from_step <= 4:
        s4 = job.steps[4]
        s4.start_time = time.time()

        if job.do_add_signature:
            sig_path = pub_cfg.get("signature_video_path", "").strip()
            if sig_path:
                sig_path_obj = Path(sig_path).expanduser()
                if not sig_path_obj.exists():
                    s4.end_time = time.time(); s4.status = "error"
                    s4.output = f"[error] Signature video not found: {sig_path_obj}"
                    job.status = "error"; _save_meta(job); return
                if job.files.get("signature_appended") != "1":
                    safe_name = _sanitize_filename(job.title)
                    ext = Path(current_video).suffix or ".mp4"
                    no_sig_path = str(Path(current_video).parent / f"no_signature_{safe_name}{ext}")
                    if not Path(no_sig_path).exists() and Path(current_video).resolve() != Path(no_sig_path).resolve():
                        os.rename(current_video, no_sig_path)
                    concat_out = str(Path(current_video).parent / f"{safe_name}{ext}")
                    concat_cmd = [_video(), "concat", no_sig_path, str(sig_path_obj), "-o", concat_out]
                    if job.use_modal:
                        concat_cmd.append("--modal")
                    s4.status = "running"
                    if await _run_tracked(job, s4, *concat_cmd):
                        return
                    current_video = concat_out
                    job.files["final_video"] = current_video
                    job.files["signature_appended"] = "1"
                    s4.output += "\n✅ Signature video appended"
            else:
                s4.status = "skipped"
                s4.output = "No signature video configured"
        else:
            s4.status = "skipped"
            s4.output = "Signature disabled"

        s4.end_time = time.time()
        _save_meta(job)
    else:
        fv = job.files.get("final_video", "")
        if fv and Path(fv).exists():
            current_video = fv

    # ── Step 5: Upload to YouTube ──────────────────────────────────────────────
    if job.skip_upload:
        job.steps[5].status = "skipped"
        _save_meta(job)
    else:
        s5 = job.steps[5]
        s5.start_time = time.time()
        s5.status = "running"
        cmd = [
            _yt(), "upload", current_video,
            "--title", job.title,
            "--description", job.description,
            "--privacy", job.privacy,
        ]
        category = str(pub_cfg.get("default_category", "") or "").strip()
        if category:
            cmd += ["--category", category]
        thumb = job.files.get("thumbnail", "")
        if thumb and Path(thumb).exists():
            cmd += ["--thumbnail", thumb]
        rc, url_out = await _run(job, s5, *cmd)
        if _finish_step(job, s5, rc):
            return

        s5.end_time = time.time(); s5.status = "done"
        watch_url = url_out.strip()
        video_id = _extract_video_id(watch_url)
        if video_id:
            job.video_url = f"https://www.youtube.com/watch?v={video_id}"
            job.studio_url = f"https://studio.youtube.com/video/{video_id}/edit"
        else:
            job.video_url = watch_url
            job.studio_url = ""
        s5.output = f"Uploaded: {job.video_url}"
        _save_meta(job)
        await _maybe_add_to_corpus(job, video_id, s5, current_video)
        await _maybe_post_pinned_comment(job, video_id, s5)
        await _maybe_send_telegram_alert(job, video_id, s5)

    job.status = "done"
    job.end_time = time.time()
    _save_meta(job)
