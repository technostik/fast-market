from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
from pathlib import Path

from fastapi import HTTPException

from common import structlog
from common.core.config import ConfigError, load_tool_config, save_tool_config
from common.webux.transcripts import ass_to_plain_text
from .models import DEFAULT_VIDEO_EXTENSIONS, LEGACY_VIDEO_EXTENSIONS

logger = structlog.get_logger(__name__)


def _profile_context(profile: str | None):
    @contextlib.contextmanager
    def _ctx():
        old = os.environ.get("FASTMARKET_PROFILE")
        if profile:
            os.environ["FASTMARKET_PROFILE"] = profile
        try:
            yield
        finally:
            if old is None:
                os.environ.pop("FASTMARKET_PROFILE", None)
            else:
                os.environ["FASTMARKET_PROFILE"] = old
    return _ctx()


def _load_publish_cfg(profile: str | None = None) -> dict:
    try:
        with _profile_context(profile):
            cfg = load_tool_config("youtube")
        return cfg.get("youtube", {}).get("publish", {})
    except Exception:
        return {}


def _normalize_ext_list(ext_str: str) -> list[str]:
    if not isinstance(ext_str, str):
        raise ConfigError(
            f"video_extensions must be a comma-separated string, got {type(ext_str).__name__}"
        )
    return [e.strip().lstrip(".").lower() for e in ext_str.split(",") if e.strip()]


def video_extension_set(ext_str: str) -> set[str]:
    """Suffixes accepted by the long-publish file lists, including the leading dot."""
    return {"." + e for e in _normalize_ext_list(ext_str)}


def _needs_webm_migration(ext_str: str) -> bool:
    """True when a stored config is the pre-webm legacy default (``mp4,mkv``)."""
    return set(_normalize_ext_list(ext_str)) == set(_normalize_ext_list(LEGACY_VIDEO_EXTENSIONS))


def _migrate_publish_cfg_if_needed(profile: str | None = None) -> bool:
    """Persist a legacy ``mp4,mkv`` config so it includes ``webm``.

    Returns True when a migration was written. Only the exact legacy value
    is touched — user-customized extension lists are left alone.
    """
    with _profile_context(profile):
        cfg = load_tool_config("youtube")
        youtube = cfg.get("youtube") or {}
        if not isinstance(youtube, dict):
            raise ConfigError("youtube config must be a mapping")
        pub = youtube.get("publish") or {}
        if not isinstance(pub, dict):
            raise ConfigError("youtube.publish must be a mapping")
        current = pub.get("video_extensions", "")
        if not current or not _needs_webm_migration(current):
            return False
        updated = dict(pub)
        updated["video_extensions"] = DEFAULT_VIDEO_EXTENSIONS
        _save_publish_cfg(updated)
        logger.info("long_publish_config_migrated", to=DEFAULT_VIDEO_EXTENSIONS)
        return True


def append_subtitle_flag(cmd: list[str], subtitle: str = "") -> list[str]:
    """Append ``--subtitle`` when the text is non-empty.

    The image CLI draws it only together with ``--title``.
    """
    text = (subtitle or "").strip()
    if text:
        cmd += ["--subtitle", text]
    return cmd


def append_overlay_flags(
    cmd: list[str],
    fg: str = "",
    bg: str = "",
    effect: str = "",
    size_pct: float = 0,
    offset_text: int | None = 0,
    offset_band: int | None = 0,
    band_size: int = 0,
    offset: int | None = None,
) -> list[str]:
    """Append image-CLI overlay flags. Empty values stay omitted so the
    image config default applies for that one field."""
    if fg:
        cmd += ["--overlay-fg", str(fg)]
    if bg:
        cmd += ["--overlay-bg", str(bg)]
    if effect:
        cmd += ["--overlay-effect", str(effect)]
    if size_pct:
        cmd += ["--overlay-size-pct", str(size_pct)]
    if offset is not None:
        cmd += ["--overlay-offset", str(offset)]
    if offset_text is not None:
        cmd += ["--overlay-offset-text", str(offset_text)]
    if offset_band is not None:
        cmd += ["--overlay-offset-band", str(offset_band)]
    if band_size:
        cmd += ["--overlay-band-size", str(int(band_size))]
    return cmd


def publish_overlay(pub: dict) -> tuple[str, str, str, float, int, int, int]:
    """Overlay settings from the long-publish config panel.

    ``(fg, bg, effect, size_pct, offset_text, offset_band, band_size)``.
    Blank fields are empty so the caller can let the image CLI default fill
    them. A legacy single ``thumbnail_overlay_offset`` applies to both
    offsets only when the dedicated keys are absent (explicit 0 is kept).
    """
    pub = pub or {}
    legacy = int(pub.get("thumbnail_overlay_offset") or 0)
    if "thumbnail_overlay_offset_text" in pub:
        offset_text = int(pub.get("thumbnail_overlay_offset_text") or 0)
    else:
        offset_text = legacy
    if "thumbnail_overlay_offset_band" in pub:
        offset_band = int(pub.get("thumbnail_overlay_offset_band") or 0)
    else:
        offset_band = legacy
    return (
        str(pub.get("thumbnail_overlay_fg") or "").strip(),
        str(pub.get("thumbnail_overlay_bg") or "").strip(),
        str(pub.get("thumbnail_overlay_effect") or "").strip(),
        float(pub.get("thumbnail_overlay_size_pct") or 0),
        offset_text,
        offset_band,
        int(pub.get("thumbnail_overlay_band_size") or 0),
    )


def _save_publish_cfg(pub: dict, profile: str | None = None) -> None:
    try:
        with _profile_context(profile):
            cfg = load_tool_config("youtube")
            yt = cfg.setdefault("youtube", {})
            yt["publish"] = pub
            save_tool_config("youtube", cfg)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save config: {exc}")


def _long_meta_path(source: str) -> Path:
    p = Path(source)
    return p.parent / f"{p.stem}-long-meta.json"


def _save_meta(job) -> None:
    """Persist the job sidecar, merging with what is already on disk.

    The sidecar is shared with the YT Thumbnail tab (``files.thumbnail``,
    ``files.thumbnail_base``, ``thumbnail_version``, the saved suggestions)
    and with earlier runs on the same video. A run started *after* the user
    already composed a thumbnail — typically with "Generate thumbnail"
    unchecked — has nothing to write for those keys, so rewriting the file
    wholesale used to erase the thumbnail and make it impossible to push.
    Merge instead: keys this job knows win, everything else is kept.
    """
    existing = _load_meta(job.source)
    meta: dict = {
        "source": job.source,
        "completed_steps": [i for i, s in enumerate(job.steps) if s.status == "done"],
        "skipped_steps": [i for i, s in enumerate(job.steps) if s.status == "skipped"],
        "files": job.files,
    }
    if job.title:
        meta["title"] = job.title
    if job.description:
        meta["description"] = job.description
    if job.source_urls:
        meta["source_urls"] = job.source_urls
    if job.description_prefix:
        meta["description_prefix"] = job.description_prefix
    if getattr(job, "title_override", ""):
        meta["title_override"] = job.title_override
    if getattr(job, "description_override", ""):
        meta["description_override"] = job.description_override
    if getattr(job, "profile", ""):
        meta["profile"] = job.profile
    if job.thumbnail_overlay_title:
        meta["thumbnail_overlay_title"] = job.thumbnail_overlay_title
    if getattr(job, "thumbnail_overlay_subtitle", ""):
        meta["thumbnail_overlay_subtitle"] = job.thumbnail_overlay_subtitle
    if job.thumbnail_prompt:
        meta["thumbnail_prompt"] = job.thumbnail_prompt
    if job.do_generate_thumbnail is not True:
        meta["do_generate_thumbnail"] = job.do_generate_thumbnail
    if getattr(job, "rhythm_silence", False):
        meta["rhythm_silence"] = True
    if job.transcript_text:
        meta["transcript_text"] = job.transcript_text
    if job.video_url:
        meta["video_url"] = job.video_url
    if job.studio_url:
        meta["studio_url"] = job.studio_url
    if getattr(job, "pinned_comment_id", ""):
        meta["pinned_comment_id"] = job.pinned_comment_id
    if getattr(job, "pinned_comment_url", ""):
        meta["pinned_comment_url"] = job.pinned_comment_url
    meta["do_add_to_corpus"] = bool(getattr(job, "do_add_to_corpus", True))
    if getattr(job, "corpus_video_id", ""):
        meta["corpus_video_id"] = job.corpus_video_id
    if getattr(job, "corpus_handle", ""):
        meta["corpus_handle"] = job.corpus_handle
    merged = dict(existing)
    merged.update(meta)
    merged["files"] = {**(existing.get("files") or {}), **job.files}
    try:
        with open(_long_meta_path(job.source), "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _load_meta(source: str) -> dict:
    try:
        p = _long_meta_path(source)
        if p.exists():
            with open(p, encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _yt() -> str:
    return shutil.which("youtube") or "youtube"


def _message() -> str:
    return shutil.which("message") or "message"


def _pr() -> str:
    return shutil.which("prompt") or "prompt"


def _video() -> str:
    return shutil.which("video") or "video"


def _sound() -> str:
    return shutil.which("sound") or "sound"


def _image() -> str:
    return shutil.which("image") or "image"


def _stem(p: str) -> str:
    return Path(p).stem


def _dir(p: str) -> Path:
    return Path(p).resolve().parent


#: Image extensions adopted as an existing thumbnail when generation is off.
_THUMB_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}


def _latest_thumbnail(source: str) -> str:
    """Newest ``<stem>_thumb_*`` next to ``source`` (empty string if none).

    The YT Thumbnail tab writes its versions there. Used when a run has
    thumbnail generation disabled: the user may already have composed one
    (before this run, possibly before the meta existed), and it should stay
    the current thumbnail instead of being reported as missing.
    """
    p = Path(source).expanduser()
    candidates = [
        f
        for f in p.parent.glob(f"{p.stem}_thumb_*.*")
        if f.is_file() and f.suffix.lower() in _THUMB_IMAGE_EXTENSIONS
    ]
    if not candidates:
        return ""
    newest = max(candidates, key=lambda f: f.stat().st_mtime)
    return str(newest.resolve())


def _extract_video_id(url: str) -> str:
    m = re.search(r"[?&]v=([a-zA-Z0-9_-]+)", url)
    return m.group(1) if m else ""


def _job_env(job) -> dict:
    """Return environment dict for a job with correct FASTMARKET_PROFILE.

    Creates a copy of os.environ with FASTMARKET_PROFILE set to the job's profile,
    so subprocesses inherit the correct profile regardless of concurrent jobs.
    """
    import os
    env = os.environ.copy()
    if getattr(job, "profile", ""):
        env["FASTMARKET_PROFILE"] = job.profile
    return env


#: Kept as a module attribute so existing `from .utils import _ass_to_plain_text`
#: imports keep working; the implementation is shared with yt_thumbnail.
_ass_to_plain_text = ass_to_plain_text


async def _get_video_duration(path: str) -> float:
    import subprocess
    result = await asyncio.to_thread(
        subprocess.run,
        [
            "ffprobe", "-v", "quiet",
            "-show_entries", "format/duration",
            "-of", "default=noprint_wrappers:1:nokey=1",
            path,
        ],
        capture_output=True, text=True,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        return 0.0


def _sanitize_filename(title: str) -> str:
    safe = re.sub(r'[<>:"/\\|?*\n\r\t]', '', title)
    safe = safe.strip()
    safe = safe.strip('.-')
    return safe[:100] if safe else "video"


def _validate_urls(urls: list[str]) -> list[str]:
    result = []
    for u in urls:
        u = u.strip()
        if u and (u.startswith("http://") or u.startswith("https://")):
            result.append(u)
    return result


async def _run(job, step, *cmd: str):
    from .state import set_active_proc, clear_active_proc

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_job_env(job),
    )
    set_active_proc(proc)
    try:
        async def _stream(stream, prefix):
            # Split on both separators: ffmpeg/MoviePy progress ends with '\r'.
            pending = ""
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                parts = re.split(r"[\r\n]", pending + chunk.decode(errors="replace"))
                pending = parts.pop()
                for line in parts:
                    text = line.strip()
                    if text and step:
                        if step.output:
                            step.output += "\n"
                        step.output += f"{prefix}{text}"
                if len(pending) > 200_000:
                    pending = ""
            if pending:
                text = pending.strip()
                if text and step:
                    if step.output:
                        step.output += "\n"
                    step.output += f"{prefix}{text}"

        await asyncio.gather(
            _stream(proc.stdout, ""),
            _stream(proc.stderr, "[err] "),
            proc.wait(),
        )
    finally:
        clear_active_proc()
    rc = proc.returncode or 0
    out = ""
    if step and step.output:
        out = step.output.splitlines()[-1]
    return rc, out


async def _run_capture(step, *cmd: str):
    """Like ``_run`` but returns the full stdout text (for parsing JSON)."""
    from .state import set_active_proc, clear_active_proc

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    set_active_proc(proc)
    stdout_chunks: list[str] = []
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
                    if stream is proc.stdout:
                        stdout_chunks.append(text)
                    if text and step:
                        if step.output:
                            step.output += "\n"
                        step.output += f"{prefix}{text}"
            if buf:
                text = buf.decode(errors="replace").rstrip()
                if stream is proc.stdout:
                    stdout_chunks.append(text)
                if text and step:
                    if step.output:
                        step.output += "\n"
                    step.output += f"{prefix}{text}"

        await asyncio.gather(
            _stream(proc.stdout, ""),
            _stream(proc.stderr, "[err] "),
            proc.wait(),
        )
    finally:
        clear_active_proc()
    rc = proc.returncode or 0
    return rc, "\n".join(stdout_chunks)


def _parse_timestamp(ts: str) -> float | None:
    """Parse a cut point into seconds. Accepts ``MM:SS``, ``HH:MM:SS`` or a bare
    number of seconds. Returns ``None`` for an empty/unparseable value."""
    ts = (ts or "").strip()
    if not ts:
        return None
    if ":" in ts:
        parts: list[float] = []
        for p in ts.split(":"):
            try:
                parts.append(float(p))
            except ValueError:
                return None
        if not parts:
            return None
        parts.reverse()
        seconds = 0.0
        for i, v in enumerate(parts):
            seconds += v * (60 ** i)
        return seconds
    try:
        return float(ts)
    except ValueError:
        return None
