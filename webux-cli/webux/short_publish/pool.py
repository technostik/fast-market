from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import shutil

from .models import (
    DEFAULT_AD_PLACEMENT,
    DEFAULT_SUBTITLE_POSITION,
    DEFAULT_VIDEO_SOURCE_PATH,
    STEP_NAMES,
    is_no_signature_source,
    normalize_ad_placement,
    resolve_ad_video,
)
from common.core.profile import resolve_profile
from .utils import _load_publish_cfg, _load_meta, _meta_path, _get_video_duration_cli_sync


@dataclass
class PoolItem:
    source: str
    title_override: str = ""
    profile: str = ""
    description_prefix: str = ""
    source_urls: list[str] = field(default_factory=list)
    skip_upload: bool = False
    transcript_mode: str = "normal"
    # Processing options chosen when the item was queued. They must be stored on
    # the item (and in .publish-pool.json): the worker creates the Job later and
    # used to hardcode remove-silence/burn-subtitles/modal to True.
    # subtitle_position uses the video CLI names (middle|bottom|top|top-left).
    do_remove_silence: bool = True
    do_burn_subtitles: bool = True
    subtitle_position: str = DEFAULT_SUBTITLE_POSITION
    use_modal: bool = True
    do_normalize_volume: bool = False
    do_charisma: bool = True
    do_add_signature: bool = True
    do_ignore_post_publish: bool = False
    do_pinned_comment: bool | None = None
    pinned_comment_text: str | None = None
    # "Advertise" choice for this item: when True the profile's ad message
    # (read from config at publish time) opens the description + pinned comment
    # and the selected ad video is concatenated to the published video.
    do_add_pub: bool = False
    ad_video: str = ""
    ad_placement: str = DEFAULT_AD_PLACEMENT
    do_telegram_alert: bool | None = None
    do_add_to_corpus: bool = True
    cut_time: str = ""
    status: str = "queued"  # queued | processing | finished | skipped | error
    added_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    job_id: Optional[str] = None  # set when processing starts
    video_url: str = ""
    studio_url: str = ""
    elapsed_seconds: Optional[float] = None
    error_message: str = ""
    title: str = ""
    check_result: Optional[str] = None
    charisma_score: str = ""
    charisma_notes: str = ""
    retry_from_step: Optional[int] = None
    retry_count: int = 0
    duration_seconds: Optional[float] = None
    # Duration (seconds) of the final video that was/has been uploaded to YouTube.
    # Persisted from job.upload_duration_seconds so it survives processing end.
    upload_duration_seconds: Optional[float] = None
    # Pre-signature clip length (cut + silence removal). Shown on a finished row.
    trimmed_duration_seconds: Optional[float] = None


_pool: list[PoolItem] = []
_pool_state = {"running": False, "current": None}
# When False, get_pool_state() must NOT auto-restart the worker (e.g. after an
# explicit Stop). Set back to True by start_pool()/add_to_pool().
_pool_auto_start = True
_worker_task: Optional[asyncio.Task] = None


def _pool_file() -> Path:
    pub = _load_publish_cfg()
    base = Path(pub.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH)).expanduser()
    return base / ".publish-pool.json"


def _load_pool_from_disk():
    global _pool
    p = _pool_file()
    if not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        _pool = [
            PoolItem(
                source=item["source"],
                profile=item.get("profile") or _load_meta(item["source"]).get("profile") or resolve_profile(),
                title_override=item.get("title_override", ""),
                description_prefix=item.get("description_prefix", ""),
                source_urls=item.get("source_urls", []),
                skip_upload=item.get("skip_upload", False),
                transcript_mode=item.get("transcript_mode") or ("groq" if item.get("use_groq") else "normal"),
                do_remove_silence=item.get("do_remove_silence", True),
                do_burn_subtitles=item.get("do_burn_subtitles", True),
                subtitle_position=item.get("subtitle_position") or DEFAULT_SUBTITLE_POSITION,
                use_modal=item.get("use_modal", True),
                do_normalize_volume=item.get("do_normalize_volume", False),
                do_charisma=item.get("do_charisma", True),
                do_add_signature=item.get("do_add_signature", True),
                do_ignore_post_publish=item.get("do_ignore_post_publish", False),
                do_pinned_comment=item.get("do_pinned_comment"),
                pinned_comment_text=item.get("pinned_comment_text"),
                do_add_pub=item.get("do_add_pub", False),
                ad_video=item.get("ad_video", ""),
                ad_placement=item.get("ad_placement", DEFAULT_AD_PLACEMENT),
                do_telegram_alert=item.get("do_telegram_alert"),
                do_add_to_corpus=item.get("do_add_to_corpus", True),
                cut_time=item.get("cut_time", ""),
                # processing items were interrupted by server restart — reset them
                status="queued" if item.get("status") == "processing" else item.get("status", "queued"),
                added_at=item.get("added_at", time.time()),
                finished_at=item.get("finished_at"),
                video_url=item.get("video_url", ""),
                studio_url=item.get("studio_url", ""),
                title=item.get("title", "") or _load_meta(item["source"]).get("title", ""),
                check_result=item.get("check_result"),
                charisma_score=item.get("charisma_score", ""),
                charisma_notes=item.get("charisma_notes", ""),
                retry_count=item.get("retry_count", 0),
                retry_from_step=item.get("retry_from_step"),
                duration_seconds=item.get("duration_seconds"),
                upload_duration_seconds=item.get("upload_duration_seconds"),
                trimmed_duration_seconds=item.get("trimmed_duration_seconds"),
            )
            for item in data.get("items", [])
            # never treat a no_signature_* intermediate as a pool source
            if not is_no_signature_source(Path(item["source"]))
        ]
    except Exception:
        pass


def _save_pool_to_disk():
    p = _pool_file()
    data = {
        "items": [
            {
                "source": it.source,
                "profile": it.profile,
                "title_override": it.title_override,
                "description_prefix": it.description_prefix,
                "source_urls": it.source_urls,
                "skip_upload": it.skip_upload,
                "transcript_mode": it.transcript_mode,
                "do_remove_silence": it.do_remove_silence,
                "do_burn_subtitles": it.do_burn_subtitles,
                "subtitle_position": it.subtitle_position,
                "use_modal": it.use_modal,
                "do_normalize_volume": it.do_normalize_volume,
                "do_charisma": it.do_charisma,
                "do_add_signature": it.do_add_signature,
                "do_ignore_post_publish": it.do_ignore_post_publish,
                "do_pinned_comment": it.do_pinned_comment,
                "pinned_comment_text": it.pinned_comment_text,
                "do_add_pub": it.do_add_pub,
                "ad_video": it.ad_video,
                "ad_placement": it.ad_placement,
                "do_telegram_alert": it.do_telegram_alert,
                "do_add_to_corpus": it.do_add_to_corpus,
                "cut_time": it.cut_time,
                "status": it.status,
                "added_at": it.added_at,
                "finished_at": it.finished_at,
                "video_url": it.video_url,
                "studio_url": it.studio_url,
                "title": it.title,
                "check_result": it.check_result,
                "charisma_score": it.charisma_score,
                "charisma_notes": it.charisma_notes,
                "retry_count": it.retry_count,
                "retry_from_step": it.retry_from_step,
                "duration_seconds": it.duration_seconds,
                "upload_duration_seconds": it.upload_duration_seconds,
                "trimmed_duration_seconds": it.trimmed_duration_seconds,
            }
            for it in _pool
        ]
    }
    try:
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def _create_meta(source: str, description_prefix: str = "", source_urls: list[str] | None = None):
    meta_path = Path(source).with_name(Path(source).stem + "-meta.json")
    meta = {
        "source": source,
        "description_prefix": description_prefix,
        "source_urls": source_urls or [],
        "status": "queued",
        "added_at": time.time(),
    }
    try:
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    except Exception:
        pass


def _update_meta_status(source: str, status: str):
    meta_path = Path(source).with_name(Path(source).stem + "-meta.json")
    if not meta_path.exists():
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["status"] = status
        if status in ("finished", "skipped", "error"):
            meta["finished_at"] = time.time()
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    except Exception:
        pass


def add_to_pool(source: str, description_prefix: str = "", source_urls: list[str] | None = None, skip_upload: bool = False, transcript_mode: str = "normal", do_normalize_volume: bool = False, do_charisma: bool = True, do_add_signature: bool = True, do_ignore_post_publish: bool = False, title_override: str = "", cut_time: str = "", do_pinned_comment: bool | None = None, pinned_comment_text: str | None = None, profile: str | None = None, do_add_to_corpus: bool = True, do_remove_silence: bool = True, do_burn_subtitles: bool = True, use_modal: bool = True, subtitle_position: str = DEFAULT_SUBTITLE_POSITION, do_telegram_alert: bool | None = None, do_add_pub: bool = False, ad_video: str = "", ad_placement: str = DEFAULT_AD_PLACEMENT) -> bool:
    src = str(Path(source).expanduser().resolve())
    if is_no_signature_source(Path(src)):
        return False
    if any(item.source == src for item in _pool):
        return False
    source_urls = source_urls or []
    if not profile:
        profile = resolve_profile()
    ad_video = resolve_ad_video(_load_publish_cfg(profile), ad_video)
    try:
        ad_placement = normalize_ad_placement(ad_placement)
    except ValueError:
        ad_placement = DEFAULT_AD_PLACEMENT
    item = PoolItem(source=src, profile=profile, title_override=title_override, description_prefix=description_prefix, source_urls=source_urls, skip_upload=skip_upload, transcript_mode=transcript_mode, do_remove_silence=do_remove_silence, do_burn_subtitles=do_burn_subtitles, subtitle_position=subtitle_position, use_modal=use_modal, do_normalize_volume=do_normalize_volume, do_charisma=do_charisma, do_add_signature=do_add_signature, do_ignore_post_publish=do_ignore_post_publish, do_pinned_comment=do_pinned_comment, pinned_comment_text=pinned_comment_text, do_add_pub=do_add_pub, ad_video=ad_video, ad_placement=ad_placement, do_telegram_alert=do_telegram_alert, do_add_to_corpus=do_add_to_corpus, cut_time=cut_time, duration_seconds=_get_video_duration_cli_sync(src))
    _pool.append(item)
    _create_meta(src, description_prefix, source_urls)
    _save_pool_to_disk()
    start_pool()  # begin processing immediately (preserves add → run UX)
    return True


def redo_item(source: str) -> bool:
    src = str(Path(source).expanduser().resolve())
    for it in _pool:
        if it.source == src:
            it.status = "queued"
            it.finished_at = None
            it.elapsed_seconds = None
            it.error_message = ""
            it.job_id = None
            it.retry_count = 0
            _update_meta_status(src, "queued")
            _save_pool_to_disk()
            start_pool()
            return True
    return False


def _find_pool_item(source: str):
    """Find a pool item by resolved path, raw path, then basename.

    Old pool files (or entries added from another cwd/symlink) can store a
    path that does not compare equal to ``Path(source).resolve()``. Mirror
    ``remove_from_pool``'s fallbacks so a failed row always retries.
    """
    src = str(Path(source).expanduser().resolve())
    src_raw = str(Path(source).expanduser())
    exact = next(
        (it for it in _pool if it.source in (src, src_raw)),
        None,
    )
    if exact is not None:
        return exact
    base = Path(src).name
    return next((it for it in _pool if Path(it.source).name == base), None)


def retry_item(source: str) -> dict:
    """Requeue an error/stopped pool item, resuming from the first failed step.

    Each subsequent retry goes back one more step (progressive rollback).
    Returns ``{"ok": bool, ...}`` so the UI can explain a no-op instead of
    silently ignoring it.
    """
    it = _find_pool_item(source)
    if it is None:
        return {"ok": False, "error": f"Pool item not found: {source}"}
    if it.status not in ("error", "stopped"):
        return {
            "ok": False,
            "error": f"Pool item is not failed (status: {it.status})",
        }

    src = it.source
    if not Path(src).expanduser().exists():
        # Legacy pool files can hold a path relative to another cwd. The
        # caller's path matched this item by basename, so prefer it when it
        # exists, and heal the pool entry so the worker sees the real file.
        candidate = str(Path(source).expanduser().resolve())
        if Path(candidate).exists():
            src = candidate
            it.source = candidate

    # The worker's source-missing guard would fail the retry immediately, so
    # report it here where the UI can act on it.
    if not Path(src).expanduser().exists():
        return {
            "ok": False,
            "error": f"Source file not found: {src} — remove the pool item "
                     "and re-add an existing file.",
        }

    meta = _load_meta(src)
    completed = set(meta.get("completed_steps", []))
    skipped = set(meta.get("skipped_steps", []))
    passed = completed | skipped
    # First step not yet completed or skipped is the retry entry point
    base_from_step = 0
    for i in range(len(STEP_NAMES)):
        if i not in passed:
            base_from_step = i
            break
    else:
        # All steps passed — shouldn't happen for error/stopped, but fallback to 0
        base_from_step = 0
    it.retry_count += 1
    from_step = max(0, base_from_step - it.retry_count)
    it.status = "queued"
    it.finished_at = None
    it.elapsed_seconds = None
    it.error_message = ""
    it.job_id = None
    it.retry_from_step = from_step
    _update_meta_status(src, "queued")
    _save_pool_to_disk()
    start_pool()
    return {
        "ok": True,
        "from_step": from_step,
        "retry_count": it.retry_count,
    }


def remove_from_pool(source: str) -> bool:
    src = str(Path(source).expanduser().resolve())
    # Fallback identity when the file was deleted/moved: compare the raw
    # expanded path too, so resolve() symlink/cwd differences can't strand
    # an error entry in the pool.
    src_raw = str(Path(source).expanduser())
    global _pool
    before = len(_pool)
    removed_sources: list[str] = []
    kept: list[PoolItem] = []
    for it in _pool:
        if it.source == src or it.source == src_raw:
            removed_sources.append(it.source)
        else:
            kept.append(it)
    if len(kept) == before:
        # Last resort: match by basename so a stale entry whose parent dir
        # moved/renamed (or a differently-resolved but same-file path) can
        # still be deleted from the UI instead of being stuck in error state.
        base = Path(src).name
        kept = [it for it in _pool if Path(it.source).name != base]
        removed_sources = [it.source for it in _pool if Path(it.source).name == base]
    _pool = kept
    if len(_pool) < before:
        # A processed (finished) item keeps its meta marked "finished", which hides
        # it from the source list. On removal we reset that state so the video can
        # be selected and added to the pool again (re-processed fresh).
        _reset_meta_for_requeue(src)
        for rs in removed_sources:
            if rs != src:
                _reset_meta_for_requeue(rs)
        _save_pool_to_disk()
        return True
    return False


def _reset_meta_for_requeue(src: str):
    """Clear the terminal/finished state of a source's meta so it reappears in the
    source video selector and can be re-added to the pool from scratch."""
    meta_path = Path(src).with_name(Path(src).stem + "-meta.json")
    if not meta_path.exists():
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["status"] = "queued"
        meta.pop("completed_steps", None)
        meta.pop("skipped_steps", None)
        meta.pop("finished_at", None)
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    except Exception:
        pass


def set_item_upload_duration(source: str, seconds: float) -> None:
    """Store the processed-video duration on the matching pool item so the UI
    can show it after rename and before YouTube upload."""
    src = str(Path(source).expanduser().resolve())
    for it in _pool:
        if it.source == src:
            it.upload_duration_seconds = seconds
            _save_pool_to_disk()
            return


def set_item_trimmed_duration(source: str, seconds: float) -> None:
    """Store the pre-signature clip length so a finished row can show it."""
    src = str(Path(source).expanduser().resolve())
    for it in _pool:
        if it.source == src:
            it.trimmed_duration_seconds = seconds
            _save_pool_to_disk()
            return


def _positive_seconds(seconds) -> Optional[float]:
    """A measured length. 0 is a failed probe, not a real duration."""
    if isinstance(seconds, (int, float)) and seconds > 0:
        return float(seconds)
    return None


def _remember_upload_duration(it: PoolItem, seconds: float) -> float:
    """Keep a recovered length on the pool item and replace a stored 0 in the meta.

    Do not write ``.publish-pool.json`` from here. ``get_pool_state()`` is a
    read, and tests replace the in-memory pool: a save on this path overwrote
    the real pool with a fixture item.
    """
    it.upload_duration_seconds = seconds
    meta_path = _meta_path(it.source)
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not _positive_seconds(meta.get("upload_duration_seconds")):
                meta["upload_duration_seconds"] = seconds
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return seconds


def _recover_upload_duration(it: PoolItem) -> Optional[float]:
    """Length of the file that was or would be uploaded.

    A stored 0 comes from the broken ffprobe flags and must be re-probed.
    Never fall back to the source-file length.
    """
    known = _positive_seconds(it.upload_duration_seconds)
    if known:
        return known
    meta = _load_meta(it.source)
    known = _positive_seconds(meta.get("upload_duration_seconds"))
    if known:
        return _remember_upload_duration(it, known)
    files = meta.get("files") or {}
    for key in ("final_video", "no_signature", "subtitled", "no_silence"):
        path = str(files.get(key) or "")
        if not path or not Path(path).expanduser().exists():
            continue
        seconds = _get_video_duration_cli_sync(str(Path(path).expanduser()))
        if seconds > 0:
            return _remember_upload_duration(it, seconds)
    return None


def _backfill_trimmed_duration(it: PoolItem) -> Optional[float]:
    """Recover the pre-signature length for a finished item that predates the field.

    Prefer the meta value, then probe ``files.no_signature`` if that file is
    still on disk. If no outro was appended, the upload file *is* the trimmed
    clip. Never guess from the upload length once a signature was concatenated.
    A stored 0 is a failed probe, not a measured length.
    """
    known = _positive_seconds(it.trimmed_duration_seconds)
    if known:
        return known
    meta = _load_meta(it.source)
    stored = meta.get("trimmed_duration_seconds")
    if isinstance(stored, (int, float)) and stored > 0:
        it.trimmed_duration_seconds = float(stored)
        return it.trimmed_duration_seconds
    files = meta.get("files") or {}
    no_sig = str(files.get("no_signature") or "")
    if no_sig and Path(no_sig).expanduser().exists():
        seconds = _get_video_duration_cli_sync(str(Path(no_sig).expanduser()))
        if seconds > 0:
            it.trimmed_duration_seconds = seconds
            return seconds
    if files.get("signature_appended") != "1" and _positive_seconds(it.upload_duration_seconds):
        it.trimmed_duration_seconds = it.upload_duration_seconds
        return it.trimmed_duration_seconds
    return None


def set_item_upload_result(
    source: str,
    profile: str = "",
    video_url: str = "",
    studio_url: str = "",
    title: str = "",
) -> None:
    """Point an existing pool item at its latest successful upload.

    Re-uploads run outside the pool worker, so the worker's post-run bookkeeping
    never happens: without this the row would keep the old channel/profile and
    the old ▶ Watch / ✏️ Studio links.
    """
    src = str(Path(source).expanduser().resolve())
    src_raw = str(Path(source).expanduser())
    for it in _pool:
        if it.source not in (src, src_raw):
            continue
        changed = False
        if profile and it.profile != profile:
            it.profile = profile
            changed = True
        if video_url and it.video_url != video_url:
            it.video_url = video_url
            changed = True
        if studio_url and it.studio_url != studio_url:
            it.studio_url = studio_url
            changed = True
        if title and it.title != title:
            it.title = title
            changed = True
        if changed:
            _save_pool_to_disk()
        return


def clear_pool_cut_time(source: str) -> None:
    """Reset the one-time cut_time on a pool item so the video is not re-cut on
    a later resume/requeue. No-op when the item has no pending cut_time."""
    src = str(Path(source).expanduser().resolve())
    for it in _pool:
        if it.source == src and it.cut_time:
            it.cut_time = ""
            _save_pool_to_disk()
            return


def is_busy() -> bool:
    """Cheap, side-effect-free probe: True while the pool worker is active.

    Deliberately does not call ``get_pool_state()``: that function auto-starts
    the worker, which a polling toolbar must never trigger.
    """
    return bool(_pool_state["running"])


def get_pool_state() -> dict:
    # Auto-start the pool worker only if it is not explicitly stopped and
    # there is work to do. After an explicit Stop, _pool_auto_start is False so
    # status polls never silently restart the pool.
    if not _pool_state["running"] and _pool_auto_start:
        has_pending = any(
            it.status == "queued" or it.status == "processing"
            for it in _pool
        )
        if has_pending:
            start_pool()
    items = []
    for it in _pool:
        item_dict = {
            "source": it.source,
            # Profile (YouTube account) chosen when the item was added to the pool.
            # Older entries may only carry it in their meta log.
            "profile": it.profile or _load_meta(it.source).get("profile") or resolve_profile(),
            "title_override": it.title_override,
            "description_prefix": it.description_prefix,
            "source_urls": it.source_urls,
            "skip_upload": it.skip_upload,
            "do_add_to_corpus": it.do_add_to_corpus,
            "do_telegram_alert": it.do_telegram_alert,
            "do_add_pub": it.do_add_pub,
            "ad_video": it.ad_video,
            "ad_placement": it.ad_placement,
            # Processing options the item was queued with (shown on the row so a
            # "no silence removal" / "local processing" run is visible).
            "do_remove_silence": it.do_remove_silence,
            "do_burn_subtitles": it.do_burn_subtitles,
            "subtitle_position": it.subtitle_position,
            "use_modal": it.use_modal,
            "status": it.status,
            "added_at": it.added_at,
            "finished_at": it.finished_at,
            "job_id": it.job_id,
            "video_url": it.video_url,
            "studio_url": it.studio_url,
            "elapsed_seconds": it.elapsed_seconds,
            "error_message": it.error_message,
            "title": it.title,
            "check_result": it.check_result,
            "charisma_score": it.charisma_score,
            "charisma_notes": it.charisma_notes,
            "retry_count": it.retry_count,
            "duration_seconds": it.duration_seconds if it.duration_seconds is not None
                else _get_video_duration_cli_sync(it.source),
        }
        # If processing and we have a job_id, attach live job status
        if it.job_id and it.status == "processing":
            from .register import _jobs
            job = _jobs.get(it.job_id)
            if job:
                item_dict["job"] = job.to_dict()
                if job.upload_duration_seconds is not None:
                    item_dict["upload_duration_seconds"] = job.upload_duration_seconds
                if job.trimmed_duration_seconds is not None:
                    item_dict["trimmed_duration_seconds"] = job.trimmed_duration_seconds
        if not _positive_seconds(item_dict.get("upload_duration_seconds")):
            item_dict["upload_duration_seconds"] = _recover_upload_duration(it)
        if item_dict.get("trimmed_duration_seconds") is None:
            item_dict["trimmed_duration_seconds"] = (
                it.trimmed_duration_seconds
                if it.trimmed_duration_seconds is not None
                else _backfill_trimmed_duration(it)
            )
        items.append(item_dict)

    return {
        "running": _pool_state["running"],
        "current": _pool_state["current"],
        "items": items,
    }


async def _pool_worker():
    global _pool_state
    while _pool_state["running"]:
        next_item = next((it for it in _pool if it.status == "queued"), None)
        if not next_item:
            await asyncio.sleep(0.2)
            continue

        _pool_state["current"] = next_item.source
        next_item.status = "processing"
        _update_meta_status(next_item.source, "processing")
        _save_pool_to_disk()

        # ── Source file missing guard ───────────────────────────────────────────
        if not Path(next_item.source).expanduser().exists():
            next_item.status = "error"
            next_item.finished_at = time.time()
            next_item.error_message = (
                f"[source] Source file not found: {next_item.source}\n"
                "Remove this item from the pool manually (pool/remove) and re-add an existing file."
            )
            _update_meta_status(next_item.source, "error")
            _save_pool_to_disk()
            _pool_state["current"] = None
            next_item.job_id = None
            continue

        # Create Job and store job_id so UI can show progress
        try:
            from .register import _create_publish_job  # circular-safe

            job = _create_publish_job(
                source=next_item.source,
                description_prefix=next_item.description_prefix,
                source_urls=next_item.source_urls,
                skip_upload=next_item.skip_upload,
                transcript_mode=next_item.transcript_mode,
                do_remove_silence=next_item.do_remove_silence,
                do_burn_subtitles=next_item.do_burn_subtitles,
                subtitle_position=next_item.subtitle_position,
                use_modal=next_item.use_modal,
                do_normalize_volume=next_item.do_normalize_volume,
                do_charisma=next_item.do_charisma,
                do_add_signature=next_item.do_add_signature,
                do_ignore_post_publish=next_item.do_ignore_post_publish,
                title_override=next_item.title_override,
                cut_time=next_item.cut_time,
                do_pinned_comment=next_item.do_pinned_comment,
                pinned_comment_text=next_item.pinned_comment_text,
                do_add_pub=next_item.do_add_pub,
                ad_video=next_item.ad_video,
                ad_placement=next_item.ad_placement,
                do_telegram_alert=next_item.do_telegram_alert,
                profile=next_item.profile,
                do_add_to_corpus=next_item.do_add_to_corpus,
            )
            next_item.job_id = job.job_id
            _save_pool_to_disk()

            from .pipeline import _run_pipeline_from, _run_job_safely
            from_step = next_item.retry_from_step if next_item.retry_from_step is not None else 0
            next_item.retry_from_step = None
            await _run_job_safely(_run_pipeline_from(job, from_step), job)

            # Persist measured durations so they survive processing end.
            if isinstance(getattr(job, "upload_duration_seconds", None), (int, float)) and job.upload_duration_seconds > 0:
                next_item.upload_duration_seconds = job.upload_duration_seconds
            if isinstance(getattr(job, "trimmed_duration_seconds", None), (int, float)) and job.trimmed_duration_seconds > 0:
                next_item.trimmed_duration_seconds = job.trimmed_duration_seconds

            if job.status == "error":
                next_item.status = "error"
                next_item.finished_at = time.time()
                if job.start_time:
                    next_item.elapsed_seconds = round(time.time() - job.start_time, 1)
                # Collect error details from the failed step
                for s in job.steps:
                    if s.status == "error" and s.output:
                        next_item.error_message = f"[{s.name}] {s.output}"
                        break
                _update_meta_status(next_item.source, "error")
            elif job.status == "stopped":
                next_item.status = "stopped"
                next_item.finished_at = time.time()
                if job.start_time:
                    next_item.elapsed_seconds = round(time.time() - job.start_time, 1)
                next_item.error_message = "Stopped by user"
                _update_meta_status(next_item.source, "stopped")
            else:
                next_item.status = "finished"
                next_item.finished_at = time.time()
                next_item.retry_count = 0
                next_item.video_url = job.video_url or ""
                next_item.studio_url = job.studio_url or ""
                next_item.title = job.title or ""
                next_item.check_result = job.check_result
                next_item.charisma_score = job.files.get("charisma_score", "")
                next_item.charisma_notes = job.files.get("charisma_notes", "")
                if job.end_time and job.start_time:
                    next_item.elapsed_seconds = round(job.end_time - job.start_time, 1)
                elif job.start_time:
                    next_item.elapsed_seconds = round(time.time() - job.start_time, 1)
                _update_meta_status(next_item.source, "finished")
        except Exception as exc:
            next_item.status = "error"
            next_item.finished_at = time.time()
            next_item.error_message = str(exc)
            if 'job' in locals() and job and job.start_time:
                next_item.elapsed_seconds = round(time.time() - job.start_time, 1)
            _update_meta_status(next_item.source, "error")

        _save_pool_to_disk()
        _pool_state["current"] = None
        next_item.job_id = None

        await asyncio.sleep(0.2)

    _pool_state["current"] = None


def start_pool():
    global _worker_task, _pool_state, _pool_auto_start
    _pool_auto_start = True
    # ``running`` alone is not proof the worker is alive: the task can finish
    # (crash or cancel) while the flag stays True, and then a retry would be
    # queued with nothing draining the queue. Recreate the task in that case.
    if (
        _pool_state["running"]
        and _worker_task is not None
        and not _worker_task.done()
    ):
        return
    _pool_state["running"] = True
    if _worker_task is None or _worker_task.done():
        _worker_task = asyncio.create_task(_pool_worker())


def stop_pool():
    global _pool_state, _pool_auto_start
    _pool_state["running"] = False
    _pool_auto_start = False


def skip_current():
    cur = _pool_state.get("current")
    if not cur:
        return
    for it in _pool:
        if it.source == cur and it.status == "processing":
            it.status = "skipped"
            it.finished_at = time.time()
            _update_meta_status(cur, "skipped")
            _save_pool_to_disk()
            break
    _pool_state["current"] = None


_UNFINISHED = {"queued", "processing", "error", "stopped", "skipped"}


def redo_unfinished():
    """Requeue every unfinished pool item and start processing them all."""
    requeued = False
    for it in _pool:
        if it.status in _UNFINISHED:
            it.status = "queued"
            it.finished_at = None
            it.elapsed_seconds = None
            it.error_message = ""
            it.job_id = None
            it.retry_count = 0
            _update_meta_status(it.source, "queued")
            requeued = True
    _save_pool_to_disk()
    if requeued:
        start_pool()


def _move_file_to_dir(src: Path, dest_dir: Path) -> None:
    """Move ``src`` into ``dest_dir``, renaming on name collision."""
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        return
    dest = dest_dir / src.name
    if dest.exists():
        i = 1
        while (dest_dir / f"{src.stem}_{i}{src.suffix}").exists():
            i += 1
        dest = dest_dir / f"{src.stem}_{i}{src.suffix}"
    try:
        shutil.move(str(src), str(dest))
    except Exception:
        pass


def clear_finished(archive_path: str | None = None, trash_path: str | None = None, profile: str | None = None):
    global _pool
    pub = _load_publish_cfg(profile)
    if archive_path is None:
        archive_path = pub.get("archive_path") or pub.get("archive_dir")
    if trash_path is None:
        trash_path = pub.get("trash_path") or pub.get("trash_dir")
    archive_dir = Path(archive_path).expanduser() if archive_path else None
    trash_dir = Path(trash_path).expanduser() if trash_path else None

    finished_items = [it for it in _pool if it.status == "finished"]
    if archive_dir or trash_dir:
        for it in finished_items:
            src = Path(it.source)
            meta = _load_meta(str(src))
            files = meta.get("files") or {}
            final_video = files.get("final_video")

            to_archive: list[Path] = []
            if final_video:
                fv = Path(final_video)
                if fv.is_file():
                    to_archive.append(fv)

            to_trash: set[Path] = set()
            for key, val in files.items():
                if key == "final_video":
                    continue
                if not val:
                    continue
                p = Path(val)
                if p.is_file():
                    to_trash.add(p)
            if src.is_file():
                to_trash.add(src)
            meta_path = _meta_path(str(src))
            if meta_path.is_file():
                to_trash.add(meta_path)
            # no_signature_* intermediates are not tracked in meta files; sweep them.
            try:
                for candidate in src.parent.iterdir():
                    if candidate.is_file() and candidate.name.lower().startswith("no_signature_"):
                        to_trash.add(candidate)
            except Exception:
                pass

            if archive_dir and to_archive:
                for p in to_archive:
                    _move_file_to_dir(p, archive_dir)
            if trash_dir and to_trash:
                for p in to_trash:
                    _move_file_to_dir(p, trash_dir)

    _pool = [it for it in _pool if it.status != "finished"]
    _save_pool_to_disk()


async def rerun_check(source: str) -> str | None:
    from .utils import _pr, _stem, _job_env
    src = str(Path(source).expanduser().resolve())
    item = next((it for it in _pool if it.source == src), None)
    if not item:
        return None
    pub = _load_publish_cfg(item.profile)
    check_prompt = pub.get("default_check_prompt", "").strip()
    if not check_prompt:
        return None
    d = Path(pub.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH)).expanduser().resolve()
    txt_path = d / f"{_stem(src)}_transcript.txt"
    if not txt_path.exists():
        return None
    # Create a minimal job-like object for _job_env
    class _JobProxy:
        profile = item.profile
    proc = await asyncio.create_subprocess_exec(
        _pr(), "apply", check_prompt, f"transcript=@{txt_path}",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_job_env(_JobProxy()),
    )
    stdout, _ = await proc.communicate()
    result = stdout.decode(errors="replace").strip() if proc.returncode == 0 else None
    if result is not None:
        item.check_result = result
        _save_pool_to_disk()
    return result


def find_pool_item(source: str) -> dict | None:
    src = str(Path(source).expanduser().resolve())
    for it in _pool:
        if it.source == src:
            return {
                "source": it.source,
                "description_prefix": it.description_prefix,
                "source_urls": it.source_urls,
                "video_url": it.video_url,
                "studio_url": it.studio_url,
            }
    return None