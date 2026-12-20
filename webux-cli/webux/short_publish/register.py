from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, UploadFile, File
from fastapi.responses import FileResponse
from pydantic import BaseModel

from common.core.profile import resolve_profile
from common.core.paths import get_profiles_config_base
from common.webux.base import WebuxPluginManifest
from common.webux.telegram_targets import (
    discover_telegram_targets,
    load_telegram_targets,
)

from .models import (
    Job,
    Step,
    STEP_NAMES,
    DEFAULT_SUBTITLE_POSITION,
    DEFAULT_AD_PLACEMENT,
    DEFAULT_VIDEO_SOURCE_PATH,
    DEFAULT_VIDEO_EXTENSIONS,
    _INTERMEDIATE_RE,
    _STEP_FILE_KEYS,
    is_no_signature_source,
    normalize_ad_placement,
    normalize_ad_videos,
    normalize_subtitle_position,
    resolve_ad_video,
)
from .utils import (
    _load_publish_cfg,
    _save_publish_cfg,
    _load_meta,
    _pr,
    _stem,
    _ass_to_plain_text,
    _validate_urls,
    _get_video_duration_cli,
)
from .pool import (
    add_to_pool,
    remove_from_pool,
    redo_item,
    retry_item,
    get_pool_state,
    start_pool,
    stop_pool,
    skip_current,
    redo_unfinished,
    _load_pool_from_disk,
    clear_finished,
    rerun_check,
    is_busy as pool_is_busy,
)

router = APIRouter()


@router.get("/profiles")
async def list_profiles():
    base = get_profiles_config_base()
    names = []
    if base.exists():
        for p in sorted(base.iterdir()):
            if p.is_dir():
                names.append(p.name)
    return {"profiles": names, "active": resolve_profile()}

_load_pool_from_disk()
_jobs: dict[str, Job] = {}

def _is_intermediate(path: Path) -> bool:
    return bool(_INTERMEDIATE_RE.search(path.stem))


def _validated_subtitle_position(value: str | None) -> str:
    """Validate the subtitle placement chosen in the run form.

    Mirrors `video burn-subtitles --position`; an unknown value fails the request
    instead of reaching ffmpeg.
    """
    try:
        return normalize_subtitle_position(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validated_ad_placement(value: str | None) -> str:
    try:
        return normalize_ad_placement(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _is_busy() -> bool:
    """True while the pool worker or an immediate publish job is active.

    Feeds ``GET /api/system/busy`` so the toolbar locks profile switching.
    """
    if pool_is_busy():
        return True
    return any(
        job.status not in ("done", "error", "stopped")
        for job in list(_jobs.values())
    )


from .pipeline import _run_pipeline_from, _run_post_publish_step, _run_transcript_script, _run_job_safely, compose_description, pub_message  # noqa: E402


def _create_publish_job(source: str, description_prefix: str = "", source_urls: list[str] | None = None, skip_upload: bool = False, transcript_mode: str = "normal", do_normalize_volume: bool = False, do_charisma: bool = True, do_add_signature: bool = True, do_ignore_post_publish: bool = False, title_override: str = "", cut_time: str = "", do_pinned_comment: bool | None = None, pinned_comment_text: str | None = None, profile: str | None = None, do_add_to_corpus: bool = True, do_remove_silence: bool = True, do_burn_subtitles: bool = True, use_modal: bool = True, subtitle_position: str = DEFAULT_SUBTITLE_POSITION, do_telegram_alert: bool | None = None, do_add_pub: bool = False, ad_video: str = "", ad_placement: str = DEFAULT_AD_PLACEMENT) -> Job:
    """Create (but do not start) a publish Job. Used by pool worker.
    Respects publish config for default prompts etc.

    The processing options (``do_remove_silence``, ``do_burn_subtitles``,
    ``subtitle_position``, ``use_modal``) are the ones stored on the pool item:
    hardcoding them here made every queued video run all three steps whatever
    the run form said.
    """
    if not profile:
        profile = resolve_profile()
    pub = _load_publish_cfg(profile)
    job_id = str(uuid.uuid4())
    meta = _load_meta(source)
    restored_files: dict[str, str] = {}
    try:
        for k, v in (meta.get("files") or {}).items():
            if v and Path(str(v)).expanduser().exists():
                restored_files[str(k)] = str(v)
    except Exception:
        restored_files = {}
    job_ad_video = resolve_ad_video(pub, ad_video)
    try:
        job_ad_placement = normalize_ad_placement(ad_placement)
    except ValueError:
        job_ad_placement = DEFAULT_AD_PLACEMENT
    job = Job(
        job_id=job_id,
        source=source,
        profile=profile,
        title_override=title_override,
        prompt_title=pub.get("default_title_prompt", "youtube-title"),
        prompt_summary=pub.get("default_description_prompt", "youtube-summary"),
        prompt_check=pub.get("default_check_prompt", ""),
        do_remove_silence=do_remove_silence,
        do_burn_subtitles=do_burn_subtitles,
        subtitle_position=subtitle_position,
        transcript_mode=transcript_mode,
        language=pub.get("language", "fr"),
        model=pub.get("model", "medium"),
        privacy=pub.get("privacy", "unlisted"),
        description_prefix=description_prefix,
        source_urls=source_urls or [],
        do_add_pub=do_add_pub,
        ad_video=job_ad_video,
        ad_placement=job_ad_placement,
        skip_upload=skip_upload,
        use_modal=use_modal,
        do_normalize_volume=do_normalize_volume,
        do_charisma=do_charisma,
        do_add_signature=do_add_signature,
        do_ignore_post_publish=do_ignore_post_publish,
        do_pinned_comment=do_pinned_comment if do_pinned_comment is not None else bool(pub.get("short_pinned_comment_enabled", False)),
        pinned_comment_text=pinned_comment_text if pinned_comment_text is not None else str(pub.get("short_pinned_comment_text", "") or ""),
        do_telegram_alert=do_telegram_alert if do_telegram_alert is not None else bool(pub.get("short_telegram_alert_enabled", False)),
        do_add_to_corpus=do_add_to_corpus,
        cut_time=cut_time,
        steps=[Step(name=n) for n in STEP_NAMES],
        upload_duration_seconds=meta.get("upload_duration_seconds"),
        trimmed_duration_seconds=meta.get("trimmed_duration_seconds"),
        files=restored_files,
        title=meta.get("title", ""),
        description=meta.get("description", ""),
        description_raw=meta.get("description_raw", ""),
        transcript_text=meta.get("transcript_text", ""),
        check_result=meta.get("check_result"),
        record_processing_options=True,
    )
    job.pinned_comment_id = str(meta.get("pinned_comment_id", "") or "")
    job.pinned_comment_url = str(meta.get("pinned_comment_url", "") or "")
    job.corpus_video_id = str(meta.get("corpus_video_id", "") or "")
    job.corpus_handle = str(meta.get("corpus_handle", "") or "")
    _jobs[job_id] = job
    return job


async def _run_single_publish_job(source: str, description_prefix: str = "", source_urls: list[str] | None = None, skip_upload: bool = False):
    """Legacy direct run (kept for compatibility)."""
    job = _create_publish_job(source, description_prefix, source_urls, skip_upload)
    await _run_job_safely(_run_pipeline_from(job, 0), job)


# ── Config API ────────────────────────────────────────────────────────────────

@router.get("/config")
async def get_config(profile: str | None = Query(default=None)):
    if not profile:
        profile = resolve_profile()
    from .utils import _profile_context
    with _profile_context(profile):
        pub = _load_publish_cfg()
    return {
        "video_source_path": pub.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH),
        "video_extensions": pub.get("video_extensions", DEFAULT_VIDEO_EXTENSIONS),
        "signature": pub.get("signature", ""),
        "signature_video_path": pub.get("signature_video_path", ""),
        "short_pub_message": pub.get("short_pub_message", ""),
        "short_ad_videos": normalize_ad_videos(pub.get("short_ad_videos") or []),
        "short_ad_video": resolve_ad_video(pub),
        "short_ad_placement": normalize_ad_placement(pub.get("short_ad_placement", DEFAULT_AD_PLACEMENT)),
        "short_advertise_enabled": bool(pub.get("short_advertise_enabled", False)),
        "post_publish_script": pub.get("post_publish_script", ""),
        "transcript_script": pub.get("transcript_script", ""),
        "default_title_prompt": pub.get("default_title_prompt", "youtube-title"),
        "default_description_prompt": pub.get("default_description_prompt", "youtube-summary"),
        "default_check_prompt": pub.get("default_check_prompt", ""),
        "transcript_mode": pub.get("transcript_mode", "normal"),
        "modal_usage_url": pub.get("modal_usage_url", "https://modal.com/settings/usage"),
        "short_pinned_comment_enabled": pub.get("short_pinned_comment_enabled", False),
        "short_pinned_comment_text": pub.get("short_pinned_comment_text", ""),
        "short_telegram_alert_enabled": pub.get("short_telegram_alert_enabled", False),
        "telegram_alert_target": pub.get("telegram_alert_target", ""),
        "short_telegram_alert_template": pub.get("short_telegram_alert_template", ""),
        "default_category": pub.get("default_category", ""),
        "language": pub.get("language", "fr"),
        "model": pub.get("model", "medium"),
        "privacy": pub.get("privacy", "unlisted"),
        "archive_path": pub.get("archive_path", ""),
        "trash_path": pub.get("trash_path", ""),
    }


class ConfigSaveRequest(BaseModel):
    video_source_path: str = DEFAULT_VIDEO_SOURCE_PATH
    video_extensions: str = DEFAULT_VIDEO_EXTENSIONS
    signature: str = ""
    signature_video_path: str = ""
    short_pub_message: str = ""
    # None = keep the profile's existing ad-video settings.
    short_ad_videos: list[str] | None = None
    short_ad_video: str | None = None
    short_ad_placement: str | None = None
    short_advertise_enabled: bool | None = None
    post_publish_script: str = ""
    transcript_script: str = ""
    default_title_prompt: str = "youtube-title"
    default_description_prompt: str = "youtube-summary"
    default_check_prompt: str = ""
    transcript_mode: str = "normal"
    modal_usage_url: str = "https://modal.com/settings/usage"
    short_pinned_comment_enabled: bool = False
    short_pinned_comment_text: str = ""
    short_telegram_alert_enabled: bool = False
    telegram_alert_target: str = ""
    short_telegram_alert_template: str = ""
    default_category: str = ""
    language: str = ""
    model: str = ""
    archive_path: str = ""
    trash_path: str = ""

@router.post("/config")
async def save_config(req: ConfigSaveRequest, profile: str | None = Query(default=None)):
    if not profile:
        profile = resolve_profile()
    from .utils import _profile_context
    with _profile_context(profile):
        pub = _load_publish_cfg()
        pub["video_source_path"] = req.video_source_path
        pub["video_extensions"] = req.video_extensions
        pub["signature"] = req.signature
        pub["signature_video_path"] = req.signature_video_path
        pub["short_pub_message"] = req.short_pub_message.strip()
        if req.short_ad_videos is not None:
            pub["short_ad_videos"] = normalize_ad_videos(req.short_ad_videos)
        if req.short_ad_video is not None:
            pub["short_ad_video"] = req.short_ad_video.strip()
        if req.short_ad_placement is not None:
            try:
                pub["short_ad_placement"] = normalize_ad_placement(req.short_ad_placement)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if req.short_advertise_enabled is not None:
            pub["short_advertise_enabled"] = bool(req.short_advertise_enabled)
        # Keep the persisted choice valid for the possibly edited list.
        pub["short_ad_video"] = resolve_ad_video(pub, str(pub.get("short_ad_video", "") or ""))
        pub["short_ad_placement"] = normalize_ad_placement(pub.get("short_ad_placement", DEFAULT_AD_PLACEMENT))
        pub["post_publish_script"] = req.post_publish_script
        pub["transcript_script"] = req.transcript_script
        pub["default_title_prompt"] = req.default_title_prompt
        pub["default_description_prompt"] = req.default_description_prompt
        pub["default_check_prompt"] = req.default_check_prompt
        pub["transcript_mode"] = req.transcript_mode
        pub["modal_usage_url"] = req.modal_usage_url
        pub["short_pinned_comment_enabled"] = req.short_pinned_comment_enabled
        pub["short_pinned_comment_text"] = req.short_pinned_comment_text
        pub["short_telegram_alert_enabled"] = req.short_telegram_alert_enabled
        pub["telegram_alert_target"] = req.telegram_alert_target
        pub["short_telegram_alert_template"] = req.short_telegram_alert_template.strip()
        pub["default_category"] = req.default_category
        pub["language"] = req.language
        pub["model"] = req.model
        pub["archive_path"] = req.archive_path
        pub["trash_path"] = req.trash_path
        _save_publish_cfg(pub)
    return {"ok": True}


@router.post("/ad-choice")
async def save_ad_choice(body: dict, profile: str | None = Query(default=None)):
    """Persist the run form's Advertise checkbox/ad video/placement for a profile.

    Called as soon as the checkbox or either selectbox changes so the choice is
    profile-scoped and survives reruns, restarts, page refreshes and switching
    to another profile and back. Only these keys are touched.
    """
    if not profile:
        profile = resolve_profile()
    from .utils import _profile_context
    with _profile_context(profile):
        pub = _load_publish_cfg()
        requested_video = str(body.get("ad_video", body.get("short_ad_video", "")) or "").strip()
        chosen = resolve_ad_video(pub, requested_video)
        requested_placement = body.get(
            "ad_placement", body.get("short_ad_placement", pub.get("short_ad_placement", DEFAULT_AD_PLACEMENT))
        )
        try:
            placement = normalize_ad_placement(requested_placement or DEFAULT_AD_PLACEMENT)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        requested_enabled = body.get("advertise", body.get("short_advertise_enabled"))
        if requested_enabled is None:
            enabled = bool(pub.get("short_advertise_enabled", False))
        else:
            enabled = bool(requested_enabled)
        pub["short_ad_video"] = chosen
        pub["short_ad_placement"] = placement
        pub["short_advertise_enabled"] = enabled
        _save_publish_cfg(pub)
    return {
        "ok": True,
        "short_ad_video": chosen,
        "short_ad_placement": placement,
        "short_advertise_enabled": enabled,
    }


@router.get("/telegram-targets")
async def telegram_targets(profile: str | None = Query(default=None)):
    """List the Telegram targets of a profile (from its message config)."""
    if not profile:
        profile = resolve_profile()
    try:
        return load_telegram_targets(profile)
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"Could not read telegram targets: {exc}"
        ) from exc


@router.post("/telegram-targets/discover")
async def telegram_targets_discover(profile: str | None = Query(default=None)):
    """Ask message-cli to discover chats and refresh the target list."""
    if not profile:
        profile = resolve_profile()
    try:
        await discover_telegram_targets(profile)
        return load_telegram_targets(profile)
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"Telegram discovery failed: {exc}"
        ) from exc


# ── Video list API ────────────────────────────────────────────────────────────

@router.get("/list-videos")
async def list_videos(
    path: str | None = Query(default=None),
    extensions: str | None = Query(default=None),
    profile: str | None = Query(default=None),
    show_all: bool = Query(default=False),
):
    if not path or not extensions:
        # Resolve the profile's publish config so the page picker shows the
        # videos of the profile it is editing, not the server-wide one.
        pub = _load_publish_cfg(profile) if profile else {}
        path = path or pub.get("video_source_path") or DEFAULT_VIDEO_SOURCE_PATH
        extensions = extensions or pub.get("video_extensions") or DEFAULT_VIDEO_EXTENSIONS
    d = Path(path).expanduser()
    if not d.exists() or not d.is_dir():
        return {"videos": [], "error": f"Directory not found: {path}"}
    exts = {("." + e.strip().lstrip(".")).lower() for e in extensions.split(",") if e.strip()}

    # Collect all pipeline output file paths (no_silence, subtitled, final_video, etc.)
    # from existing meta files so we can exclude them from the source list.
    pipeline_outputs: set[str] = set()
    for meta_file in d.glob("*-meta.json"):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            for val in meta.get("files", {}).values():
                if val:
                    resolved = str(Path(val).resolve())
                    pipeline_outputs.add(resolved)
        except Exception:
            pass

    files = sorted(
        [
            f for f in d.iterdir()
            if f.suffix.lower() in exts
            # _nosilence/_cut/_subtitled intermediates are always hidden.
            and not _is_intermediate(f)
            # Under "Show all", every original is listed — including the renamed
            # final and no_signature_* clips. The default view keeps hiding them.
            and (show_all or not is_no_signature_source(f))
            and (show_all or str(f.resolve()) not in pipeline_outputs)
        ],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )

    # Build video list, hiding finished ones and tagging resumable ones
    visible = []
    for f in files:
        meta_path = f.with_name(f.stem + "-meta.json")
        resumable = False
        # Rendered file (renamed final, no_signature_* clip, …) vs original source.
        rendered = _is_intermediate(f) or is_no_signature_source(f) or str(f.resolve()) in pipeline_outputs
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not show_all and meta.get("status") == "finished":
                    continue
                completed = set(meta.get("completed_steps", []))
                skipped = set(meta.get("skipped_steps", []))
                passed = completed | skipped
                if not show_all and set(range(len(STEP_NAMES))).issubset(passed):
                    continue  # all steps done via immediate publish (no pool "finished" marker)
                available = [c + 1 for c in passed if c + 1 < len(STEP_NAMES)]
                resumable = bool(available)
            except Exception:
                pass
        visible.append((f, resumable, rendered))

    return {
        "videos": [
            {"name": f.name, "path": str(f), "mtime": f.stat().st_mtime, "resumable": resumable,
             "rendered": rendered,
             "duration": await _get_video_duration_cli(str(f))}
            for f, resumable, rendered in visible
        ]
    }


# ── Prompt list API ───────────────────────────────────────────────────────────

@router.get("/list-prompts")
async def list_prompts(profile: str | None = Query(default=None)):
    pr = _pr()
    # Scope the prompt CLI to the requested profile without mutating the
    # process-wide FASTMARKET_PROFILE (a running job may own it).
    env = dict(os.environ)
    if profile:
        env["FASTMARKET_PROFILE"] = profile
    proc = await asyncio.create_subprocess_exec(
        pr, "list", "--names-only",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout, _ = await proc.communicate()
    names = [n.strip() for n in stdout.decode(errors="replace").splitlines() if n.strip()]
    return {"prompts": names}


class QuickPromptRequest(BaseModel):
    prompt_name: str
    content: str
    profile: str | None = None


@router.post("/quick-prompt")
async def quick_prompt(req: QuickPromptRequest):
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write(req.content)
        tmp = f.name
    try:
        from .utils import _job_env
        class _JobProxy:
            profile = req.profile or resolve_profile()
        proc = await asyncio.create_subprocess_exec(
            _pr(), "apply", req.prompt_name, f"content=@{tmp}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_job_env(_JobProxy()),
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode:
            err = stderr.decode(errors="replace").strip()
            return {"ok": False, "error": err or f"Exit code {proc.returncode}"}
        result = stdout.decode(errors="replace").strip()
        return {"ok": True, "result": result}
    finally:
        try:
            Path(tmp).unlink(missing_ok=True)
        except Exception:
            pass


# ── Video preview API ─────────────────────────────────────────────────────────

_MIME = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
}

@router.get("/video-preview")
async def video_preview(file: str = Query(...)):
    p = Path(file).expanduser().resolve()
    if not p.exists():
        raise HTTPException(status_code=404, detail="Video not found")
    mime = _MIME.get(p.suffix.lower(), "video/mp4")
    return FileResponse(str(p), media_type=mime)


@router.get("/download")
async def download_file(file: str = Query(...)):
    p = Path(file).expanduser().resolve()
    if not p.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(str(p), filename=p.name)


@router.post("/upload-external")
async def upload_external(file: UploadFile = File(...)):
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")
    ext = Path(file.filename).suffix.lower()
    if ext not in {".mp4", ".mkv", ".mov", ".webm"}:
        raise HTTPException(status_code=400, detail="Unsupported video format")
    pub_cfg = _load_publish_cfg()
    source_dir = Path(pub_cfg.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH)).expanduser()
    source_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(file.filename).stem
    dest = source_dir / f"{stem}{ext}"
    if dest.exists():
        dest = source_dir / f"{stem}_{uuid.uuid4().hex[:8]}{ext}"
    with open(dest, "wb") as f:
        f.write(await file.read())
    return {"path": str(dest), "name": file.filename}


# ── Job API ───────────────────────────────────────────────────────────────────

class StartRequest(BaseModel):
    source: str
    title: str = ""
    prompt_title: str
    prompt_summary: str
    prompt_check: str = ""
    do_remove_silence: bool = True
    do_burn_subtitles: bool = True
    subtitle_position: str = DEFAULT_SUBTITLE_POSITION
    transcript_mode: str = "normal"
    language: str = ""
    model: str = ""
    privacy: str = "unlisted"
    profile: str = ""
    description_prefix: str = ""
    source_urls: list[str] = []
    skip_upload: bool = False
    use_modal: bool = True
    do_normalize_volume: bool = False
    do_charisma: bool = True
    do_add_signature: bool = True
    ignore_post_publish: bool = False
    do_add_pub: bool = False
    ad_video: str = ""
    ad_placement: str = ""
    do_pinned_comment: bool | None = None
    pinned_comment_text: str | None = None
    do_telegram_alert: bool | None = None
    do_add_to_corpus: bool = True
    cut_time: str = ""
    profile: str = ""


class ResumeRequest(BaseModel):
    source: str
    title: str = ""
    prompt_title: str
    prompt_summary: str
    prompt_check: str = ""
    from_step: int = 3
    do_burn_subtitles: bool = True
    # Empty = keep the position recorded by the original run.
    subtitle_position: str = ""
    transcript_mode: str = "normal"
    skip_upload: bool = False
    use_modal: bool = True
    do_normalize_volume: bool = False
    do_charisma: bool = True
    do_add_signature: bool = True
    ignore_post_publish: bool = False
    # None = keep the choice recorded by the original run.
    do_add_pub: bool | None = None
    # Empty = keep the ad choice recorded by the original run, else profile.
    ad_video: str = ""
    ad_placement: str = ""
    do_pinned_comment: bool | None = None
    pinned_comment_text: str | None = None
    do_telegram_alert: bool | None = None
    # None = follow the meta log (retry of a run that already chose).
    do_add_to_corpus: bool | None = None
    language: str = ""
    model: str = ""
    privacy: str = "unlisted"
    profile: str = ""
    description_prefix: str = ""
    source_urls: list[str] = []


@router.post("/start")
async def start(req: StartRequest):
    source = str(Path(req.source).expanduser().resolve())
    if not Path(source).exists():
        raise HTTPException(status_code=400, detail=f"File not found: {source}")
    if is_no_signature_source(Path(source)):
        raise HTTPException(status_code=400, detail="Cannot publish a no_signature_* intermediate file as source")

    profile = req.profile or resolve_profile()
    pub = _load_publish_cfg(profile)
    job_id = str(uuid.uuid4())
    job = Job(
        job_id=job_id,
        source=source,
        profile=profile,
        title_override=req.title,
        prompt_title=req.prompt_title,
        prompt_summary=req.prompt_summary,
        prompt_check=req.prompt_check or pub.get("default_check_prompt", ""),
        do_remove_silence=req.do_remove_silence,
        do_burn_subtitles=req.do_burn_subtitles,
        subtitle_position=_validated_subtitle_position(req.subtitle_position),
        transcript_mode=req.transcript_mode,
        language=req.language or pub.get("language", "fr"),
        model=req.model or pub.get("model", "medium"),
        privacy=req.privacy,
        description_prefix=req.description_prefix,
        source_urls=_validate_urls(req.source_urls),
        skip_upload=req.skip_upload,
        use_modal=req.use_modal,
        do_normalize_volume=req.do_normalize_volume,
        do_charisma=req.do_charisma,
        do_add_signature=req.do_add_signature,
        do_ignore_post_publish=req.ignore_post_publish,
        do_add_pub=req.do_add_pub,
        ad_video=resolve_ad_video(pub, req.ad_video),
        ad_placement=_validated_ad_placement(
            req.ad_placement or pub.get("short_ad_placement") or DEFAULT_AD_PLACEMENT
        ),
        do_pinned_comment=req.do_pinned_comment if req.do_pinned_comment is not None else bool(pub.get("short_pinned_comment_enabled", False)),
        pinned_comment_text=req.pinned_comment_text if req.pinned_comment_text is not None else str(pub.get("short_pinned_comment_text", "") or ""),
        do_telegram_alert=req.do_telegram_alert if req.do_telegram_alert is not None else bool(pub.get("short_telegram_alert_enabled", False)),
        do_add_to_corpus=req.do_add_to_corpus,
        cut_time=req.cut_time,
        steps=[Step(name=n) for n in STEP_NAMES],
        record_processing_options=True,
    )
    _jobs[job_id] = job
    asyncio.create_task(_run_job_safely(_run_pipeline_from(job, 0), job))
    return {"job_id": job_id}


@router.get("/status/{job_id}")
async def status(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        # Return a terminal response so browsers stop polling (avoids infinite 404 loop after restart)
        return {
            "status": "done", "gone": True, "job_id": job_id,
            "steps": [], "title": "", "description": "", "files": {},
            "video_url": "", "studio_url": "", "modal_url": "", "elapsed_seconds": None,
        }
    return job.to_dict()


@router.post("/resume")
async def resume(req: ResumeRequest):
    source = str(Path(req.source).expanduser().resolve())
    if not Path(source).exists():
        raise HTTPException(status_code=400, detail=f"File not found: {source}")

    meta = _load_meta(source)
    files = dict(meta.get("files", {}))

    from_step = max(1, min(req.from_step, len(STEP_NAMES) - 1))

    # Validate required artifacts exist for the requested entry point
    if from_step >= 2:
        ass = files.get("transcript", "")
        if not ass or not Path(ass).exists():
            raise HTTPException(status_code=400, detail="Transcript (.ass) not found; cannot resume from step 2+")
    if from_step >= 3:
        txt = files.get("transcript_txt", "")
        if not txt or not Path(txt).exists():
            ass = files.get("transcript", "")
            if ass and Path(ass).exists():
                stem = _stem(source)
                txt_path = str(Path(source).parent / f"{stem}_transcript.txt")
                plain = _ass_to_plain_text(ass)
                with open(txt_path, "w", encoding="utf-8") as _f:
                    _f.write(plain)
                files["transcript_txt"] = txt_path
            else:
                raise HTTPException(status_code=400, detail="Transcript text not found; cannot resume from step 3+")

    completed_before = set(meta.get("completed_steps", []))
    skipped_before = set(meta.get("skipped_steps", []))

    profile = req.profile or meta.get("profile") or resolve_profile()
    pub_cfg = _load_publish_cfg(profile)
    job_id = str(uuid.uuid4())
    job = Job(
        job_id=job_id,
        source=source,
        profile=profile,
        title_override=req.title,
        prompt_title=req.prompt_title,
        prompt_summary=req.prompt_summary,
        prompt_check=req.prompt_check or pub_cfg.get("default_check_prompt", ""),
        do_remove_silence=False,
        do_burn_subtitles=req.do_burn_subtitles,
        # Resume re-burns from the form's choice when provided, otherwise from
        # the position the original run recorded in its meta log.
        subtitle_position=_validated_subtitle_position(
            req.subtitle_position or meta.get("subtitle_position")
        ),
        transcript_mode=req.transcript_mode,
        language=req.language or pub_cfg.get("language", "fr"),
        model=req.model or pub_cfg.get("model", "medium"),
        privacy=req.privacy,
        description_prefix=req.description_prefix or meta.get("description_prefix", ""),
        source_urls=_validate_urls(list(req.source_urls or meta.get("source_urls") or [])),
        skip_upload=req.skip_upload,
        use_modal=req.use_modal,
        do_normalize_volume=req.do_normalize_volume,
        do_charisma=req.do_charisma,
        do_add_signature=req.do_add_signature,
        do_ignore_post_publish=req.ignore_post_publish,
        do_add_pub=(
            req.do_add_pub
            if req.do_add_pub is not None
            else bool(meta.get("do_add_pub", False))
        ),
        ad_video=resolve_ad_video(
            pub_cfg, req.ad_video or str(meta.get("ad_video", "") or "")
        ),
        ad_placement=_validated_ad_placement(
            req.ad_placement
            or meta.get("ad_placement")
            or pub_cfg.get("short_ad_placement")
            or DEFAULT_AD_PLACEMENT
        ),
        do_pinned_comment=req.do_pinned_comment if req.do_pinned_comment is not None else bool(pub_cfg.get("short_pinned_comment_enabled", False)),
        pinned_comment_text=req.pinned_comment_text if req.pinned_comment_text is not None else str(pub_cfg.get("short_pinned_comment_text", "") or ""),
        do_telegram_alert=req.do_telegram_alert if req.do_telegram_alert is not None else bool(pub_cfg.get("short_telegram_alert_enabled", False)),
        do_add_to_corpus=(
            req.do_add_to_corpus
            if req.do_add_to_corpus is not None
            else bool(meta.get("do_add_to_corpus", True))
        ),
        steps=[Step(name=n) for n in STEP_NAMES],
        files=files,
        title=meta.get("title", ""),
        description=meta.get("description", ""),
        description_raw=meta.get("description_raw", ""),
        transcript_text=meta.get("transcript_text", ""),
        upload_duration_seconds=meta.get("upload_duration_seconds"),
        trimmed_duration_seconds=meta.get("trimmed_duration_seconds"),
    )
    job.pinned_comment_id = str(meta.get("pinned_comment_id", "") or "")
    job.pinned_comment_url = str(meta.get("pinned_comment_url", "") or "")
    job.corpus_video_id = str(meta.get("corpus_video_id", "") or "")
    job.corpus_handle = str(meta.get("corpus_handle", "") or "")
    for i in completed_before:
        if i < from_step:
            job.steps[i].status = "done"
    for i in skipped_before:
        if i < from_step:
            job.steps[i].status = "skipped"

    _jobs[job_id] = job
    asyncio.create_task(_run_job_safely(_run_pipeline_from(job, from_step), job))
    return {"job_id": job_id}


@router.post("/check-resume")
async def check_resume(body: dict):
    source = str(Path(body.get("source", "")).expanduser().resolve())
    meta = _load_meta(source)
    completed = set(meta.get("completed_steps", []))
    skipped = set(meta.get("skipped_steps", []))
    passed = completed | skipped
    available = sorted({c + 1 for c in passed if c + 1 < len(STEP_NAMES)})
    files = meta.get("files", {})
    step_files = [
        [
            {"path": files[k], "name": Path(files[k]).name}
            for k in keys
            if k in files and files[k] and Path(files[k]).exists()
        ]
        for keys in _STEP_FILE_KEYS
    ]
    return {
        "can_resume": bool(available),
        "profile": meta.get("profile", ""),
        "available_from_steps": available,
        "completed_steps": sorted(completed),
        "skipped_steps": sorted(skipped),
        "step_files": step_files,
        "title": meta.get("title", ""),
        "description": meta.get("description", ""),
        "source_urls": meta.get("source_urls", []),
        "description_prefix": meta.get("description_prefix", ""),
        "do_add_pub": meta.get("do_add_pub", False),
        "ad_video": meta.get("ad_video", ""),
        "ad_placement": meta.get("ad_placement", DEFAULT_AD_PLACEMENT),
        "cut_time": meta.get("cut_time", ""),
        "uploads": meta.get("uploads", []),
        "video_url": meta.get("video_url", ""),
        "studio_url": meta.get("studio_url", ""),
        "final_video": files.get("final_video", ""),
        "upload_duration_seconds": meta.get("upload_duration_seconds"),
    }


@router.post("/mark-step-done")
async def mark_step_done(body: dict):
    """Mark a specific step as done in the meta without re-running it."""
    source = str(Path(body.get("source", "")).expanduser().resolve())
    step = body.get("step")
    if step is None or not isinstance(step, int) or not (0 <= step < len(STEP_NAMES)):
        raise HTTPException(status_code=400, detail="Invalid step index")
    meta = _load_meta(source)
    completed = set(meta.get("completed_steps", []))
    skipped = set(meta.get("skipped_steps", []))
    completed.add(step)
    skipped.discard(step)
    meta["completed_steps"] = sorted(completed)
    meta["skipped_steps"] = sorted(skipped)
    try:
        p = Path(source).parent / f"{Path(source).stem}-meta.json"
        import json as _json
        p.write_text(_json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True, "completed_steps": meta["completed_steps"]}


@router.post("/redo-post-publish")
async def redo_post_publish(body: dict):
    source = str(Path(body.get("source", "")).expanduser().resolve())
    if not Path(source).exists():
        raise HTTPException(status_code=400, detail=f"File not found: {source}")

    meta = _load_meta(source)
    files = dict(meta.get("files", {}))
    final_video = files.get("final_video", source)
    if not Path(final_video).exists():
        raise HTTPException(status_code=400, detail=f"Final video not found: {final_video}")

    profile = body.get("profile") or meta.get("profile") or resolve_profile()
    pub = _load_publish_cfg(profile)
    completed_before = set(meta.get("completed_steps", []))
    skipped_before = set(meta.get("skipped_steps", []))

    job_id = str(uuid.uuid4())
    job = Job(
        job_id=job_id,
        source=source,
        profile=profile,
        prompt_title=pub.get("default_title_prompt", ""),
        prompt_summary=pub.get("default_description_prompt", ""),
        do_remove_silence=False,
        do_burn_subtitles=False,
        transcript_mode="normal",
        language=pub.get("language", "fr"),
        model=pub.get("model", "medium"),
        privacy=pub.get("privacy", "unlisted"),
        description_prefix=meta.get("description_prefix", ""),
        source_urls=meta.get("source_urls", []),
        # Redo post-publish replays the comment of the original publish: keep
        # that run's "Advertise" choice and ad selection.
        do_add_pub=bool(meta.get("do_add_pub", False)),
        ad_video=resolve_ad_video(pub, str(meta.get("ad_video", "") or "")),
        ad_placement=normalize_ad_placement(
            meta.get("ad_placement") or pub.get("short_ad_placement") or DEFAULT_AD_PLACEMENT
        ),
        skip_upload=True,
        steps=[Step(name=n) for n in STEP_NAMES],
        files=files,
        title=meta.get("title", ""),
        description=meta.get("description", ""),
        transcript_text=meta.get("transcript_text", ""),
    )
    # Restore steps 0-4 from meta; step 5 starts fresh
    for i in range(5):
        if i in completed_before:
            job.steps[i].status = "done"
        elif i in skipped_before:
            job.steps[i].status = "skipped"
        else:
            job.steps[i].status = "skipped"

    _jobs[job_id] = job
    asyncio.create_task(_run_job_safely(_run_post_publish_step(job, final_video), job))
    return {"job_id": job_id}


class ReuploadRequest(BaseModel):
    source: str
    profile: str
    privacy: str = ""
    run_post_publish: bool = True
    # None = keep the "Advertise" choice recorded by the original publish.
    do_add_pub: bool | None = None
    ad_video: str = ""
    ad_placement: str = ""
    do_pinned_comment: bool | None = None
    pinned_comment_text: str | None = None


def _rebuild_description(meta: dict, target_profile: str, add_pub: bool = False) -> tuple[str, str]:
    """Return ``(description, raw_description)`` for a re-upload on ``target_profile``.

    The stored description already carries the *original* channel's signature,
    so rebuild it from the raw LLM output and append the target profile's
    signature. When ``add_pub`` is on, the target profile's pub message opens
    the rebuilt description.
    Legacy metas (no ``description_raw``) fall back to stripping the old
    profile's pub message prefix and signature suffix when they match.
    """
    pub = _load_publish_cfg(target_profile)
    raw = str(meta.get("description_raw", "") or "").strip()
    if not raw:
        desc = str(meta.get("description", "") or "").strip()
        old_profile = str(meta.get("profile", "") or "")
        old_cfg = _load_publish_cfg(old_profile) if old_profile else {}
        old_pub = pub_message(old_cfg)
        old_sig = str(old_cfg.get("signature", "") or "").strip()
        if old_pub and desc.startswith(old_pub):
            desc = desc[len(old_pub):].lstrip()
        if old_sig and desc.endswith(old_sig):
            desc = desc[: -len(old_sig)].rstrip()
        raw = desc

    return compose_description(
        pub_message(pub) if add_pub else "",
        str(meta.get("description_prefix", "") or ""),
        _validate_urls(list(meta.get("source_urls") or [])),
        raw,
        str(pub.get("signature", "") or ""),
    ), raw


@router.post("/reupload")
async def reupload(req: ReuploadRequest):
    """Publish an already-uploaded short again on another channel.

    Starts the pipeline at the upload step with the target profile: steps 0-3
    (processing, transcript, subtitles, title/description) are reused from the
    meta log, so nothing is regenerated. The previous upload stays online (the
    YouTube CLI has no delete call) and is kept in ``uploads`` history.
    """
    source = str(Path(req.source).expanduser().resolve())
    target = (req.profile or "").strip()
    base = get_profiles_config_base()
    if not target or not (base / target).is_dir():
        raise HTTPException(status_code=400, detail=f"Unknown target profile: {target or '(empty)'}")
    if _is_busy():
        raise HTTPException(
            status_code=409,
            detail="A publish job is already running. Wait for it to finish, then re-upload.",
        )

    meta = _load_meta(source)
    files = dict(meta.get("files") or {})
    final_video = str(files.get("final_video", "") or "")
    if not final_video or not Path(final_video).expanduser().exists():
        raise HTTPException(
            status_code=400,
            detail="Processed final video not found; re-upload requires a completed step 3.",
        )
    title = str(meta.get("title", "") or "").strip()
    if not title:
        raise HTTPException(
            status_code=400,
            detail="No generated title in the meta log; use Resume to generate it first.",
        )
    # Step 4 (upload) is what we're redoing via re-upload, so we don't require it
    # to already be completed. Steps 0-3 must be done (ensured by the final_video
    # check above), and the upload step will be re-executed for the target channel.
    completed = set(meta.get("completed_steps", []))

    pub = _load_publish_cfg(target)
    add_pub = (
        req.do_add_pub
        if req.do_add_pub is not None
        else bool(meta.get("do_add_pub", False))
    )
    description, raw = _rebuild_description(meta, target, add_pub)
    privacy = (req.privacy or str(pub.get("privacy", "") or "")).strip() or "unlisted"
    urls = _validate_urls(list(meta.get("source_urls") or []))

    previous = {
        "profile": str(meta.get("profile", "") or ""),
        "video_url": str(meta.get("video_url", "") or ""),
        "studio_url": str(meta.get("studio_url", "") or ""),
    }
    uploads = [u for u in (meta.get("uploads") or []) if isinstance(u, dict)]
    for key in ("profile", "video_url", "studio_url"):
        if not previous[key]:
            for u in reversed(uploads):
                if u.get(key):
                    previous[key] = str(u[key])
                    break

    job = Job(
        job_id=str(uuid.uuid4()),
        source=source,
        profile=target,
        prompt_title=pub.get("default_title_prompt", "youtube-title"),
        prompt_summary=pub.get("default_description_prompt", "youtube-summary"),
        prompt_check=pub.get("default_check_prompt", ""),
        do_remove_silence=False,
        do_burn_subtitles=False,
        transcript_mode="normal",
        language=pub.get("language", "fr"),
        model=pub.get("model", "medium"),
        privacy=privacy,
        description_prefix=meta.get("description_prefix", ""),
        source_urls=urls,
        skip_upload=False,
        use_modal=True,
        do_normalize_volume=False,
        do_charisma=False,
        do_add_signature=False,
        do_ignore_post_publish=not req.run_post_publish,
        do_add_pub=add_pub,
        ad_video=resolve_ad_video(
            pub, req.ad_video or str(meta.get("ad_video", "") or "")
        ),
        ad_placement=_validated_ad_placement(
            req.ad_placement
            or meta.get("ad_placement")
            or pub.get("short_ad_placement")
            or DEFAULT_AD_PLACEMENT
        ),
        do_pinned_comment=(
            req.do_pinned_comment
            if req.do_pinned_comment is not None
            else bool(pub.get("short_pinned_comment_enabled", False))
        ),
        pinned_comment_text=(
            req.pinned_comment_text
            if req.pinned_comment_text is not None
            else str(pub.get("short_pinned_comment_text", "") or "")
        ),
        # No checkbox in the re-upload dialog: follow the choice recorded by the
        # original publish for this source.
        do_add_to_corpus=bool(meta.get("do_add_to_corpus", True)),
        cut_time="",
        steps=[Step(name=n) for n in STEP_NAMES],
        files=files,
        title=title,
        description=description,
        description_raw=raw,
        transcript_text=meta.get("transcript_text", ""),
        check_result=meta.get("check_result"),
        upload_duration_seconds=meta.get("upload_duration_seconds"),
        trimmed_duration_seconds=meta.get("trimmed_duration_seconds"),
    )
    skipped = set(meta.get("skipped_steps", []))
    for i in range(4):
        if i in completed:
            job.steps[i].status = "done"
        elif i in skipped:
            job.steps[i].status = "skipped"

    _jobs[job.job_id] = job
    asyncio.create_task(_run_job_safely(_run_pipeline_from(job, 4), job))
    return {
        "job_id": job.job_id,
        "profile": target,
        "title": title,
        "description": description,
        "previous": previous,
    }


async def _probe_duration(path: str) -> float | None:
    """Seconds for a video that is still on disk, or None when it cannot be read."""
    if not path or not Path(path).expanduser().exists():
        return None
    seconds = await _get_video_duration_cli(str(Path(path).expanduser()))
    return float(seconds) if seconds and seconds > 0 else None


@router.post("/review-info")
async def review_info(body: dict):
    source = str(Path(body.get("source", "")).expanduser().resolve())
    if not Path(source).exists():
        raise HTTPException(status_code=400, detail=f"File not found: {source}")
    meta = _load_meta(source)
    title = meta.get("title", "")
    description = meta.get("description", "")
    transcript_text = meta.get("transcript_text", "")
    files = meta.get("files", {})
    if not transcript_text:
        txt_path = files.get("transcript_txt", "")
        if txt_path and Path(txt_path).exists():
            transcript_text = Path(txt_path).read_text(encoding="utf-8")
        else:
            ass_path = files.get("transcript", "")
            if ass_path and Path(ass_path).exists():
                transcript_text = _ass_to_plain_text(ass_path)
    from .pool import find_pool_item
    pool_item = find_pool_item(source)
    video_url = meta.get("video_url", "") or (pool_item["video_url"] if pool_item else "")
    studio_url = meta.get("studio_url", "") or (pool_item["studio_url"] if pool_item else "")
    final_video = str(files.get("final_video") or "")
    source_duration = await _probe_duration(source)
    final_duration = await _probe_duration(final_video)
    if final_duration is None:
        stored = meta.get("upload_duration_seconds")
        if isinstance(stored, (int, float)) and stored > 0:
            final_duration = float(stored)
    return {
        "title": title,
        "description": description,
        "transcript_text": transcript_text,
        "description_prefix": meta.get("description_prefix", ""),
        "source_urls": meta.get("source_urls", []),
        "video_url": video_url,
        "studio_url": studio_url,
        "pinned_comment_id": meta.get("pinned_comment_id", ""),
        "pinned_comment_url": meta.get("pinned_comment_url", ""),
        "source": source,
        "final_video": final_video,
        "source_duration_seconds": source_duration,
        "final_duration_seconds": final_duration,
    }


@router.post("/run-transcript-script")
async def run_transcript_script(body: dict):
    source = str(Path(body.get("source", "")).expanduser().resolve())
    if not Path(source).exists():
        raise HTTPException(status_code=400, detail=f"File not found: {source}")
    meta = _load_meta(source)
    files = dict(meta.get("files", {}))
    transcript_path = files.get("transcript_txt", "")
    if not transcript_path or not Path(transcript_path).exists():
        ass_path = files.get("transcript", "")
        if ass_path and Path(ass_path).exists():
            stem = _stem(source)
            transcript_path = str(Path(source).parent / f"{stem}_transcript.txt")
            plain = _ass_to_plain_text(ass_path)
            Path(transcript_path).write_text(plain, encoding="utf-8")
            files["transcript_txt"] = transcript_path
        else:
            raise HTTPException(status_code=400, detail="Transcript not found")

    completed_before = set(meta.get("completed_steps", []))
    skipped_before = set(meta.get("skipped_steps", []))

    profile = resolve_profile()
    pub = _load_publish_cfg(profile)
    job_id = str(uuid.uuid4())
    job = Job(
        job_id=job_id,
        source=source,
        profile=profile,
        prompt_title=pub.get("default_title_prompt", ""),
        prompt_summary=pub.get("default_description_prompt", ""),
        do_remove_silence=False,
        do_burn_subtitles=False,
        transcript_mode="normal",
        language=pub.get("language", "fr"),
        model=pub.get("model", "medium"),
        privacy=pub.get("privacy", "unlisted"),
        description_prefix=meta.get("description_prefix", ""),
        source_urls=meta.get("source_urls", []),
        # Follow the choice recorded by the original publish (this job only runs
        # the transcript script, but it saves the meta log).
        do_add_pub=bool(meta.get("do_add_pub", False)),
        ad_video=resolve_ad_video(pub, str(meta.get("ad_video", "") or "")),
        ad_placement=normalize_ad_placement(
            meta.get("ad_placement") or pub.get("short_ad_placement") or DEFAULT_AD_PLACEMENT
        ),
        skip_upload=True,
        steps=[Step(name=n) for n in STEP_NAMES],
        files=files,
        title=meta.get("title", ""),
        description=meta.get("description", ""),
        transcript_text=meta.get("transcript_text", ""),
    )
    for i in range(6):
        if i in completed_before:
            job.steps[i].status = "done"
        elif i in skipped_before:
            job.steps[i].status = "skipped"
        else:
            job.steps[i].status = "skipped"

    _jobs[job_id] = job
    asyncio.create_task(_run_job_safely(_run_transcript_script(job, transcript_path), job))
    return {"job_id": job_id}


# ── Pool API ──────────────────────────────────────────────────────────────────

@router.get("/pool")
async def pool_status():
    return get_pool_state()


class PoolAddRequest(BaseModel):
    source: str
    title: str = ""
    description_prefix: str = ""
    source_urls: list[str] = []
    skip_upload: bool = False
    transcript_mode: str = "normal"
    do_remove_silence: bool = True
    do_burn_subtitles: bool = True
    subtitle_position: str = DEFAULT_SUBTITLE_POSITION
    use_modal: bool = True
    do_normalize_volume: bool = False
    do_charisma: bool = True
    do_add_signature: bool = True
    ignore_post_publish: bool = False
    do_add_pub: bool = False
    ad_video: str = ""
    ad_placement: str = DEFAULT_AD_PLACEMENT
    do_pinned_comment: bool | None = None
    pinned_comment_text: str | None = None
    do_telegram_alert: bool | None = None
    do_add_to_corpus: bool = True
    cut_time: str = ""
    profile: str = ""


@router.post("/pool/add")
async def pool_add(req: PoolAddRequest):
    ok = add_to_pool(req.source, req.description_prefix, req.source_urls, req.skip_upload, req.transcript_mode, req.do_normalize_volume, req.do_charisma, req.do_add_signature, req.ignore_post_publish, title_override=req.title, cut_time=req.cut_time, do_pinned_comment=req.do_pinned_comment, pinned_comment_text=req.pinned_comment_text, profile=req.profile or None, do_add_to_corpus=req.do_add_to_corpus, do_remove_silence=req.do_remove_silence, do_burn_subtitles=req.do_burn_subtitles, use_modal=req.use_modal, subtitle_position=_validated_subtitle_position(req.subtitle_position), do_telegram_alert=req.do_telegram_alert, do_add_pub=req.do_add_pub, ad_video=req.ad_video, ad_placement=_validated_ad_placement(req.ad_placement))
    return {"ok": ok}


@router.post("/pool/remove")
async def pool_remove(body: dict):
    src = body.get("source", "")
    ok = remove_from_pool(src)
    if not ok:
        return {"ok": False, "error": f"Pool item not found: {src}"}
    return {"ok": True}


@router.post("/pool/redo-item")
async def pool_redo_item(body: dict):
    src = body.get("source", "")
    ok = redo_item(src)
    return {"ok": ok}


@router.post("/pool/retry-item")
async def pool_retry_item(body: dict):
    src = body.get("source", "")
    # retry_item already returns {ok, error?, from_step?}; pass it through so
    # the UI can explain why a row did not restart.
    return retry_item(src)


@router.post("/pool/start")
async def pool_start():
    start_pool()
    return {"ok": True}


@router.post("/pool/stop")
async def pool_stop():
    stop_pool()
    from .state import request_stop
    request_stop()
    return {"ok": True}


@router.post("/pool/skip")
async def pool_skip():
    skip_current()
    return {"ok": True}


@router.post("/pool/redo")
async def pool_redo():
    redo_unfinished()
    return {"ok": True}


@router.post("/pool/clear-finished")
async def pool_clear_finished(profile: str | None = Query(default=None)):
    if not profile:
        profile = resolve_profile()
    clear_finished(profile=profile)
    return {"ok": True}


class RerunCheckRequest(BaseModel):
    source: str


@router.post("/pool/rerun-check")
async def pool_rerun_check(req: RerunCheckRequest):
    result = await rerun_check(req.source)
    if result is None:
        raise HTTPException(status_code=400, detail="Check failed or no transcript/prompt configured")
    return {"check_result": result}


# ── Browser visibility control ────────────────────────────────────────────────

@router.post("/browser/hide")
async def browser_hide():
    import subprocess
    try:
        subprocess.run(["browser", "hide"], check=True, capture_output=True)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/browser/show")
async def browser_show():
    import subprocess
    try:
        subprocess.run(["browser", "show"], check=True, capture_output=True)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/browser/start-silent")
async def browser_start_silent():
    import subprocess
    try:
        subprocess.run(["browser", "stop"], check=False, capture_output=True)
        r = subprocess.run(["browser", "start", "--hidden"], capture_output=True, text=True)
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or r.stdout).strip()}
        return {"ok": True, "log": r.stderr.strip()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/browser/start-visible")
async def browser_start_visible():
    import subprocess
    try:
        subprocess.run(["browser", "stop"], check=False, capture_output=True)
        r = subprocess.run(["browser", "start"], capture_output=True, text=True)
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or r.stdout).strip()}
        return {"ok": True, "log": r.stderr.strip()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/browser/screenshot")
async def browser_screenshot():
    import base64
    import subprocess
    import tempfile
    tmp = tempfile.NamedTemporaryFile(suffix=".png", prefix="publish_screenshot_", delete=False)
    tmp.close()
    try:
        subprocess.run(["browser", "screenshot", "--output", tmp.name], check=True, capture_output=True)
        data = base64.b64encode(open(tmp.name, "rb").read()).decode()
        return {"ok": True, "image": f"data:image/png;base64,{data}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Frontend ──────────────────────────────────────────────────────────────────

def register(config: dict) -> WebuxPluginManifest:
    del config
    html = (Path(__file__).parent / "frontend.html").read_text(encoding="utf-8")
    return WebuxPluginManifest(
        name="short_publish",
        tab_label="YT Short Publish",
        tab_icon="🚀",
        api_router=router,
        frontend_html=html,
        order=45,
        lazy=True,
        busy_check=_is_busy,
    )
