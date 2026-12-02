"""Cross-profile YouTube transfer for the Corpus Browser.

Three destructive/duplicating operations live here, kept out of the FastAPI
module so they can be tested without HTTP:

* remove documents (or pool rows) from the browsing profile's corpus;
* delete the videos from the browsing profile's YouTube channel;
* copy videos to another profile's channel, optionally with their corpus
  entry, optionally destroying the source once the destination is verified.

Design constraints:

* YouTube auth is per profile, and switching profiles is process-wide. Every
  YouTube call therefore goes through ``youtube --profile <name>`` in a
  subprocess (the pattern used by the publish pipelines), never by importing
  the OAuth client into the web server.
* Corpus copies are native (doc + chunks + pool row) so the destination gets
  the exact stored transcript and embeddings without re-downloading anything.
* A transfer is all-or-nothing per video: if the corpus copy or the final
  verification fails, the freshly uploaded destination video is deleted again.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

MODES = ("video", "video+corpus", "full")
PRIVACY_CHOICES = ("private", "unlisted", "public")
TRANSFER_SOURCE = "youtube"
CLI_TIMEOUT_SECONDS = 6 * 3600
THUMBNAIL_NAMES = ("maxresdefault", "hqdefault", "mqdefault")


class TransferError(Exception):
    """A single item (or the preflight) failed with a user-facing message."""


class QuotaExceeded(Exception):
    """YouTube quota or daily upload limit reached: stop the whole batch."""


# ─── subprocess wrappers ─────────────────────────────────────────────────────


def youtube_bin() -> str:
    return shutil.which("youtube") or "youtube"


def _youtube(
    profile: str, args: list[str], timeout: int = 600
) -> subprocess.CompletedProcess:
    """Run ``youtube --profile <profile> …`` with a profile-pinned environment."""
    env = os.environ.copy()
    env["FASTMARKET_PROFILE"] = profile
    return subprocess.run(
        [youtube_bin(), "--profile", profile, *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def _parse_json(text: str) -> Any:
    """Parse the JSON payload printed by a CLI command (ignoring prefixes)."""
    payload = (text or "").strip()
    if not payload:
        return None
    starts = [ix for ix in (payload.find("{"), payload.find("[")) if ix >= 0]
    if not starts:
        return None
    try:
        return json.loads(payload[min(starts) :])
    except json.JSONDecodeError:
        return None


def _cli_tail(proc: subprocess.CompletedProcess) -> str:
    """Best human message from a failed CLI subprocess.

    YouTube/Google errors are often multi-line JSON; the last line is then a
    bare ``}`` which tells the user nothing. Prefer an embedded ``message`` /
    ``errorMessage`` / ``reason`` field, else the last non-brace line.
    """
    text = (proc.stderr or proc.stdout or "").strip()
    if not text:
        return f"exit code {proc.returncode}"

    # Try the whole payload (and any single JSON object inside it) for a message.
    for candidate in (text, text[text.find("{") :] if "{" in text else ""):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            for key in ("message", "errorMessage", "error_message", "reason", "detail"):
                value = data.get(key)
                if value:
                    return str(value).strip()
            err = data.get("error")
            if isinstance(err, dict):
                for key in ("message", "reason", "status"):
                    if err.get(key):
                        return str(err[key]).strip()
            elif err:
                return str(err).strip()

    # Fall back to the last meaningful line, skipping bare braces/brackets.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    meaningful = [ln for ln in lines if ln not in ("}", "]", "{", "[")]
    if meaningful:
        return meaningful[-1]
    return lines[-1] if lines else f"exit code {proc.returncode}"


def _raise_cli_failure(
    proc: subprocess.CompletedProcess, data: Any, action: str
) -> None:
    if isinstance(data, dict) and data.get("error_type") == "quota_exceeded":
        raise QuotaExceeded(data.get("message") or "YouTube API quota exceeded.")
    text = f"{proc.stderr or ''} {proc.stdout or ''}".lower()
    # Only treat as quota when the API actually says so — the generic 403
    # "Possible causes" text also mentions quota, so match the real reason only.
    if "uploadlimitexceeded" in text or "quotaexceeded" in text:
        raise QuotaExceeded(_cli_tail(proc) or "YouTube API quota exceeded.")
    raise TransferError(f"YouTube {action} failed: {_cli_tail(proc)}")


# ─── YouTube operations ──────────────────────────────────────────────────────


def destination_channel(profile: str) -> str:
    """Return the YouTube channel_id configured for a profile."""
    from webux.corpus_browser.register import _profile_context
    from common.core.config import load_youtube_config

    with _profile_context(profile):
        config = load_youtube_config()
    channel_id = str(config.get("channel_id") or "").strip()
    if not channel_id:
        raise TransferError(
            f"Profile '{profile}' has no YouTube channel_id configured "
            "(common/youtube/config.yaml)."
        )
    return channel_id


def check_destination_auth(profile: str) -> None:
    """Fail fast when a destination profile's YouTube OAuth is unusable."""
    proc = _youtube(profile, ["stats", "-m", "1", "-F", "json"], timeout=180)
    data = _parse_json(proc.stdout)
    if proc.returncode != 0 or not isinstance(data, dict) or "total" not in data:
        _raise_cli_failure(proc, data, "destination authentication check")


def _youtube_safe_text(text: str, limit: int) -> str:
    """YouTube rejects angle brackets in titles/descriptions."""
    return text.replace("<", "").replace(">", "").strip()[:limit]


def upload_video(
    profile: str,
    path: Path,
    *,
    title: str,
    description: str,
    tags: list[str],
    privacy: str,
    thumbnail: Path | None = None,
) -> dict:
    args = [
        "upload",
        str(path),
        "--title",
        _youtube_safe_text(title, 100) or path.stem,
        "--description",
        _youtube_safe_text(description, 5000),
        "--privacy",
        privacy,
        "-F",
        "json",
    ]
    tag_text = ",".join(tags)[:500]
    if tag_text:
        args += ["--tags", tag_text]
    if thumbnail is not None:
        args += ["--thumbnail", str(thumbnail)]
    proc = _youtube(profile, args, timeout=CLI_TIMEOUT_SECONDS)
    data = _parse_json(proc.stdout)
    if proc.returncode != 0 or not isinstance(data, dict) or not data.get("ok"):
        _raise_cli_failure(proc, data, "upload")
    new_id = str(data.get("video_id") or "")
    if not new_id:
        raise TransferError("YouTube upload succeeded but returned no video id.")
    return data


def delete_videos(profile: str, video_ids: list[str]) -> dict:
    proc = _youtube(profile, ["delete", *video_ids, "-y", "-F", "json"])
    data = _parse_json(proc.stdout)
    if not isinstance(data, dict):
        _raise_cli_failure(proc, data, "delete")
    if data.get("error_type") == "quota_exceeded":
        raise QuotaExceeded(data.get("message") or "YouTube API quota exceeded.")
    problems = [
        f"{row.get('video_id')}: {row.get('error')}" for row in data.get("failed") or []
    ] + [
        f"{row.get('video_id')}: {row.get('reason')}" for row in data.get("skipped") or []
    ]
    if problems:
        raise TransferError("YouTube deletion failed — " + "; ".join(problems))
    if proc.returncode != 0:
        _raise_cli_failure(proc, data, "delete")
    return data


def video_info(profile: str, video_id: str) -> dict:
    proc = _youtube(profile, ["video-info", video_id, "-F", "json"])
    data = _parse_json(proc.stdout)
    if isinstance(data, dict) and data.get("error_type") == "quota_exceeded":
        raise QuotaExceeded(data.get("message") or "YouTube API quota exceeded.")
    if proc.returncode != 0 or not isinstance(data, list) or not data:
        _raise_cli_failure(proc, data, "video-info")
    return data[0]


def verify_upload(
    profile: str,
    video_id: str,
    *,
    channel_id: str,
    privacy: str,
    attempts: int = 240,
    delay: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    on_progress: Callable[[int, str | None, float], None] | None = None,
) -> dict:
    """Wait until the destination video exists, is processed and on-channel.

    YouTube's ``status.uploadStatus`` advances ``uploaded`` → ``processed``
    (some accounts report ``succeeded``) → or ``failed``. Processing a fresh
    upload is variable — ~40s for a short clip, minutes for a large one — so the
    default budget is ~20 minutes and progress is reported via ``on_progress``
    (called ``(attempt, upload_status, elapsed_seconds)`` each poll).

    Crucially, a slow transcode is **not** a failure: if the video has landed on
    the expected channel but is still processing when the budget runs out, the
    last info dict is returned with a private ``"_processing": True`` marker so
    the caller keeps the source and surfaces a warning instead of rolling back a
    perfectly good upload. :class:`TransferError` is raised only when the video
    never appears on the expected channel (the real failure the rollback guards
    against) or when YouTube reports ``failed``.
    """
    last: dict = {}
    on_channel_seen = False
    for index in range(max(1, attempts)):
        last = video_info(profile, video_id)
        on_channel = last.get("channel_id") == channel_id
        upload_status = last.get("upload_status")
        if upload_status == "failed":
            reason = (
                last.get("failure_reason")
                or last.get("rejection_reason")
                or "no reason given"
            )
            raise TransferError(
                f"Destination video {video_id} failed processing on "
                f"{profile}: {reason}."
            )
        ready = upload_status in ("processed", "succeeded", "", None)
        if last.get("found") and on_channel:
            on_channel_seen = True
            if ready:
                if privacy and last.get("privacy_status") != privacy:
                    raise TransferError(
                        f"Destination video privacy is "
                        f"{last.get('privacy_status')!r}, expected {privacy!r}."
                    )
                return last
        if on_progress is not None:
            on_progress(index, upload_status, index * delay)
        if index < attempts - 1:
            sleep(delay)

    # Budget exhausted. Landed-but-slow is success-with-warning, not failure.
    if on_channel_seen and last.get("channel_id") == channel_id:
        marked = dict(last)
        marked["_processing"] = True
        return marked
    raise TransferError(
        "Destination video never appeared on the target channel "
        f"(found={last.get('found')}, channel={last.get('channel_id')}, "
        f"expected channel={channel_id}). The upload did not land; the "
        f"destination copy has been rolled back."
    )


# ─── media helpers ───────────────────────────────────────────────────────────


def transfer_workdir() -> Path:
    path = Path(tempfile.gettempdir()) / "fast-market" / "transfer"
    path.mkdir(parents=True, exist_ok=True)
    return path


def source_cookies(source_config: dict, source_profile: str | None = None) -> str | None:
    """Resolve the yt-dlp cookies file for the source profile.

    Prefers an explicit ``youtube.cookies`` in the source config; otherwise
    falls back to the conventional ``<auth dir>/cookies.txt`` for the profile.
    Returns the expanded path string, or None when no cookies file is available
    (so the caller downloads anonymously).
    """
    from common.youtube.auth import resolve_cookies_path

    configured = ((source_config or {}).get("youtube") or {}).get("cookies")
    path = resolve_cookies_path(configured, source_profile)
    return str(path) if path.exists() else None


def _resolve_downloaded(target: Path, video_id: str) -> Path | None:
    """Return the finished file for a video id.

    yt-dlp appends the container extension when the template has none, and
    may leave ``.part`` files behind on failure.
    """
    if target.exists() and target.stat().st_size > 0:
        return target
    candidates = [
        path
        for path in target.parent.glob(f"{video_id}.*")
        if path.suffix in (".mp4", ".mkv", ".webm")
        and not path.name.endswith(".part")
        and path.stat().st_size > 0
    ]
    candidates.sort(key=lambda path: (path.suffix != ".mp4", path.name))
    return candidates[0] if candidates else None


def download_video(
    url: str,
    video_id: str,
    *,
    workdir: Path | None = None,
    cookies: str | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> Path:
    """Download the best mp4 for a video (cached by id) with yt-dlp."""
    import yt_dlp

    workdir = workdir or transfer_workdir()
    target = workdir / f"{video_id}.mp4"
    cached = _resolve_downloaded(target, video_id)
    if cached is not None:
        return cached

    def _hook(data: dict) -> None:
        if on_progress is None:
            return
        if data.get("status") == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            if total:
                on_progress(int(data.get("downloaded_bytes", 0) * 100 / total))
        elif data.get("status") == "finished":
            on_progress(100)

    options: dict[str, Any] = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": str(workdir / f"{video_id}.%(ext)s"),
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "fragment_retries": 3,
    }
    if cookies:
        options["cookiefile"] = cookies
    if on_progress is not None:
        options["progress_hooks"] = [_hook]

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])
    except Exception as exc:
        message = str(exc)
        lowered = message.lower()
        blocked = (
            "403" in message
            or "forbidden" in lowered
            or "sign in to confirm" in lowered
            or "not a bot" in lowered
        )
        if blocked and not cookies:
            raise TransferError(
                f"YouTube blocked the download of {video_id} "
                f"(403 / bot check). This is common for unlisted or "
                f"restricted videos downloaded anonymously. Run "
                f"`youtube setup cookies` to load your Brave session, "
                f"then retry. If it still fails, an outdated yt-dlp can "
                f"cause the same error — run `pip install -U 'yt-dlp[default]'`. "
                f"Original error: {message}"
            ) from exc
        raise TransferError(f"Download failed: {exc}") from exc
    finished = _resolve_downloaded(target, video_id)
    if finished is None:
        raise TransferError("Download produced no file.")
    return finished


def download_thumbnail(video_id: str, workdir: Path) -> Path | None:
    """Best-effort maxres/hq thumbnail download (failure is never fatal)."""
    from urllib.request import Request, urlopen

    for name in THUMBNAIL_NAMES:
        url = f"https://i.ytimg.com/vi/{video_id}/{name}.jpg"
        try:
            request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(request, timeout=20) as response:
                data = response.read()
        except Exception:
            continue
        if len(data) > 1024 and data[:3] == b"\xff\xd8\xff":
            path = workdir / f"{video_id}-thumb.jpg"
            path.write_bytes(data)
            return path
    return None


# ─── selection ───────────────────────────────────────────────────────────────


def resolve_selection(store: Any, handles: list[str]) -> list[dict]:
    """Resolve browser handles to concrete documents / pool rows.

    ``pool:<source>:<id>`` addresses a not-synced pool item; anything else is a
    document handle. The backend never trusts titles or ids sent by the
    frontend, only handles.
    """
    items: list[dict] = []
    pool_cache: dict[str, dict[str, dict]] = {}
    for handle in handles or []:
        if handle.startswith("pool:"):
            parts = handle.split(":", 2)
            if len(parts) != 3 or not parts[1] or not parts[2]:
                raise TransferError(f"Malformed pool handle: {handle}")
            source, source_id = parts[1], parts[2]
            if source not in pool_cache:
                pool_cache[source] = {
                    row["source_id"]: row
                    for row in store.get_pool_items(source, status=None)
                }
            row = pool_cache[source].get(source_id)
            if row is None:
                raise TransferError(f"Pool item not found: {handle}")
            meta = row.get("metadata") or {}
            items.append(
                {
                    "handle": handle,
                    "kind": "pool",
                    "source_plugin": source,
                    "source_id": source_id,
                    "title": meta.get("title") or source_id,
                    "url": meta.get("url"),
                    "metadata": meta,
                    "raw_text": "",
                    "duration_seconds": meta.get("duration_seconds"),
                    "privacy_status": meta.get("privacy_status"),
                }
            )
            continue
        doc = store.get_document_by_handle(handle)
        if doc is None:
            raise TransferError(f"Document not found: {handle}")
        items.append({"handle": handle, "kind": "doc", **doc})
    return items


def require_youtube(items: list[dict], *, docs_only: bool = False) -> None:
    if not items:
        raise TransferError("No videos selected.")
    foreign = [
        item.get("source_plugin") for item in items if item.get("source_plugin") != TRANSFER_SOURCE
    ]
    if foreign:
        raise TransferError(
            "Only YouTube videos can be transferred or deleted from YouTube "
            f"(got: {sorted(set(foreign))})."
        )
    if docs_only:
        pool = [item["handle"] for item in items if item.get("kind") == "pool"]
        if pool:
            raise TransferError(
                "Sync the selected pool items into the corpus before transferring them."
            )


# ─── corpus copies ───────────────────────────────────────────────────────────


def copy_corpus_entry(
    source_store: Any,
    dest_store: Any,
    item: dict,
    *,
    new_video_id: str,
    new_url: str,
    privacy: str,
    source_profile: str,
    dest_profile: str,
    dest_channel: dict,
) -> str:
    """Reproduce one document (row + chunks + pool row) in the destination DB."""
    from core.handle import make_handle
    from core.models import Document

    now = datetime.now(timezone.utc)
    title = str(item.get("title") or new_video_id)[:100]
    raw_text = str(item.get("raw_text") or "")

    metadata = dict(item.get("metadata") or {})
    metadata.update(
        {
            "id": new_video_id,
            "url": new_url,
            "privacy_status": privacy,
            "published_at": now.isoformat(),
            "channel_id": dest_channel.get("channel_id", ""),
            "channel_title": dest_channel.get("channel_title", ""),
            "transferred_from": {
                "profile": source_profile,
                "video_id": item["source_id"],
                "url": item.get("url") or "",
                "at": now.isoformat(),
            },
        }
    )
    # A copied video is not on the old channel any more.
    metadata.pop("channel_handle", None)

    document = Document(
        source_plugin=TRANSFER_SOURCE,
        source_id=new_video_id,
        title=title,
        raw_text=raw_text,
        profile=dest_profile,
        url=new_url,
        updated_at=now,
        duration_seconds=item.get("duration_seconds"),
        privacy_status=privacy,
        metadata=metadata,
    )
    document.handle = make_handle(TRANSFER_SOURCE, new_video_id, title)

    content_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    dest_store.upsert_document(document, content_hash)

    chunks = source_store.get_chunks(TRANSFER_SOURCE, item["source_id"])
    for chunk in chunks:
        chunk.source_id = new_video_id
    dest_store.replace_chunks(TRANSFER_SOURCE, new_video_id, chunks)
    dest_store.upsert_pool_item(
        TRANSFER_SOURCE,
        new_video_id,
        "synced",
        metadata=metadata,
        synced_at=now.isoformat(),
    )
    dest_store.clear_failure(TRANSFER_SOURCE, new_video_id)
    return document.handle


def remove_corpus_entry(store: Any, item: dict) -> None:
    if item.get("kind") == "pool":
        store.remove_from_pool(item["source_plugin"], item["source_id"])
        return
    if not store.delete_document(item["source_plugin"], item["source_id"]):
        raise TransferError(
            f"Document disappeared from the corpus: {item.get('handle')}"
        )


# ─── jobs ────────────────────────────────────────────────────────────────────


class _Result:
    """Mutable job result with per-item progress, mirrored to the job registry."""

    def __init__(self, items: list[dict], on_update: Callable[[dict], None] | None):
        self.items = [
            {
                "handle": item.get("handle"),
                "video_id": item.get("source_id"),
                "title": item.get("title", ""),
                "state": "pending",
                "detail": "",
                "new_video_id": None,
                "new_url": None,
                "new_handle": None,
                "error": None,
                "warning": None,
            }
            for item in items
        ]
        self.on_update = on_update
        self.done = 0
        self.failed = 0

    def update(self, index: int, **fields: Any) -> None:
        self.items[index].update(fields)
        self._emit()

    def _emit(self) -> None:
        if self.on_update is not None:
            self.on_update(self.to_dict())

    def finish(self, index: int, error: str | None = None, warning: str | None = None) -> None:
        fields: dict[str, Any] = {
            "state": "error" if error else "done",
            "error": error,
            "warning": warning,
        }
        if error:
            self.failed += 1
        else:
            self.done += 1
        self.update(index, **fields)

    def to_dict(self) -> dict:
        return {
            "total": len(self.items),
            "done": self.done,
            "failed": self.failed,
            "items": [dict(item) for item in self.items],
        }


def remove_items(
    store: Any,
    items: list[dict],
    *,
    source_profile: str,
    delete_youtube: bool,
    on_update: Callable[[dict], None] | None = None,
) -> dict:
    """Delete selected documents / pool rows, optionally from YouTube too."""
    result = _Result(items, on_update)
    result._emit()
    for index, item in enumerate(items):
        label = "deleting from YouTube" if delete_youtube else "removing"
        result.update(index, state="deleting" if delete_youtube else "removing", detail=label)
        try:
            if delete_youtube:
                delete_videos(source_profile, [item["source_id"]])
            remove_corpus_entry(store, item)
            result.finish(index)
        except QuotaExceeded:
            raise
        except Exception as exc:
            result.finish(index, error=str(exc))
    return result.to_dict()


def transfer_items(
    items: list[dict],
    *,
    source_profile: str,
    source_config: dict,
    source_store: Any,
    dest_profile: str,
    dest_store: Any,
    dest_channel_id: str,
    mode: str,
    privacy: str,
    copy_thumbnail: bool = True,
    on_update: Callable[[dict], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Download → upload → verify → (copy corpus) → (delete source)."""
    if mode not in MODES:
        raise TransferError(f"Unknown transfer mode: {mode}")
    if privacy not in PRIVACY_CHOICES:
        raise TransferError(f"Unknown privacy: {privacy}")

    result = _Result(items, on_update)
    result._emit()
    workdir = transfer_workdir()
    cookies = source_cookies(source_config, source_profile)

    for index, item in enumerate(items):
        video_id = item["source_id"]
        url = item.get("url") or f"https://www.youtube.com/watch?v={video_id}"
        new_id: str | None = None
        downloaded: Path | None = None
        thumbnail: Path | None = None
        source_deleted = False
        warning: str | None = None
        step = "download"
        try:
            result.update(index, state="downloading", detail="0%")

            def _progress(pct: int) -> None:
                result.update(index, state="downloading", detail=f"{pct}%")

            downloaded = download_video(
                str(url),
                video_id,
                workdir=workdir,
                cookies=cookies,
                on_progress=_progress,
            )

            thumbnail = (
                download_thumbnail(video_id, workdir) if copy_thumbnail else None
            )
            result.update(index, state="uploading", detail=f"to {dest_profile}")
            step = "upload"

            metadata = item.get("metadata") or {}
            tags = metadata.get("tags") or []
            if not isinstance(tags, list):
                tags = [str(tags)]
            uploaded = upload_video(
                dest_profile,
                downloaded,
                title=str(item.get("title") or video_id),
                description=str(metadata.get("description") or ""),
                tags=[str(tag) for tag in tags],
                privacy=privacy,
                thumbnail=thumbnail,
            )
            new_id = str(uploaded["video_id"])
            new_url = str(uploaded.get("url") or f"https://www.youtube.com/watch?v={new_id}")
            result.update(index, new_video_id=new_id, new_url=new_url)

            result.update(index, state="verifying", detail=f"{new_id} on {dest_profile}")
            step = "verify"

            def _verify_progress(attempt: int, status: str | None, elapsed: float) -> None:
                label = status or "uploaded"
                result.update(
                    index,
                    state="verifying",
                    detail=f"{new_id} · {label} · {elapsed:.0f}s",
                )

            channel = verify_upload(
                dest_profile,
                new_id,
                channel_id=dest_channel_id,
                privacy=privacy,
                sleep=sleep,
                on_progress=_verify_progress,
            )
            # Private marker: video landed but is still transcoding. Not a
            # failure — keep the source and warn instead of rolling back.
            still_processing = bool(channel.pop("_processing", False))
            if still_processing:
                warning = (
                    f"uploaded to {dest_profile} but YouTube is still "
                    f"processing it; source kept as a safety copy"
                )

            if mode in ("video+corpus", "full"):
                result.update(index, state="copying", detail="corpus entry")
                step = "corpus copy"
                new_handle = copy_corpus_entry(
                    source_store,
                    dest_store,
                    item,
                    new_video_id=new_id,
                    new_url=new_url,
                    privacy=privacy,
                    source_profile=source_profile,
                    dest_profile=dest_profile,
                    dest_channel=channel,
                )
                result.update(index, new_handle=new_handle)

            if mode == "full" and not still_processing:
                result.update(index, state="deleting", detail="source")
                step = "source delete"
                delete_videos(source_profile, [video_id])
                source_deleted = True
                if not source_store.delete_document(TRANSFER_SOURCE, video_id):
                    warning = "source corpus document was already gone"

            result.finish(index, warning=warning)
            for path in (downloaded, thumbnail):
                if path is not None and path.exists():
                    path.unlink()
        except QuotaExceeded as exc:
            # Abort the batch, but say which video/step hit the limit.
            raise QuotaExceeded(
                f"Item {index + 1}/{len(items)} ({video_id}) at step "
                f"'{step}': {exc}"
            ) from exc
        except Exception as exc:
            # Roll back the fresh destination video so no half-copy survives —
            # unless the source is already gone, in which case the destination
            # copy is the only remaining copy and must be kept.
            warning = None
            if new_id and not source_deleted:
                try:
                    delete_videos(dest_profile, [new_id])
                except Exception as rollback_exc:
                    warning = f"rollback failed for {new_id}: {rollback_exc}"
            result.finish(
                index,
                error=f"step '{step}': {exc}",
                warning=warning,
            )
    return result.to_dict()


def preflight(
    items: list[dict],
    *,
    source_profile: str,
    dest_profile: str,
    mode: str,
) -> str:
    """Validate a transfer before any byte moves; returns the destination channel."""
    if not items:
        raise TransferError("No videos selected.")
    if not dest_profile:
        raise TransferError("Choose a destination profile.")
    if dest_profile == source_profile:
        raise TransferError("Destination profile must differ from the source profile.")
    if mode not in MODES:
        raise TransferError(f"Unknown transfer mode: {mode}")
    channel_id = destination_channel(dest_profile)
    check_destination_auth(dest_profile)
    return channel_id


__all__ = [
    "MODES",
    "PRIVACY_CHOICES",
    "QuotaExceeded",
    "TransferError",
    "check_destination_auth",
    "copy_corpus_entry",
    "delete_videos",
    "destination_channel",
    "download_thumbnail",
    "download_video",
    "preflight",
    "remove_corpus_entry",
    "remove_items",
    "require_youtube",
    "resolve_selection",
    "source_cookies",
    "transfer_items",
    "transfer_workdir",
    "upload_video",
    "verify_upload",
    "video_info",
    "youtube_bin",
]
