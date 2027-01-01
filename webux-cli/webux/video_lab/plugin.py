"""Video Lab — pick one video/audio file and run simple, independent operations.

No pipeline, no queue, no upload: the four checkboxes map to three ``video``
CLI calls (remove-silence, extract-transcript ASS, extract-transcript JSON) and
the results are written next to the source.

The meta log is the **same** ``<stem>-meta.json`` short_publish reads, so a
Video Lab pass (silence removal + transcript) is visible to short_publish's
Resume form. That file is shared: every write merges into the existing JSON and
never rebuilds it from scratch, otherwise title/description/uploads recorded by
a publish would be erased.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from common import structlog
from common.core.config import load_tool_config
from common.core.paths import (
    get_profiles_config_base,
    get_tool_config_path,
    get_tool_data_dir,
)
from common.core.profile import SHARED, resolve_profile
from core.security import _assert_path_safe

# Shared with short_publish on purpose: the intermediate filter, the default
# source folder and the step indices must stay identical for the meta log to be
# resumable by the publish tab.
from webux.short_publish.models import (
    DEFAULT_VIDEO_EXTENSIONS,
    DEFAULT_VIDEO_SOURCE_PATH,
    STEP_NAMES,
    _INTERMEDIATE_RE,
    is_no_signature_source,
)
from webux.short_publish.utils import (
    _ass_to_plain_text,
    _get_video_duration_cli,
    _load_publish_cfg,
)

logger = structlog.get_logger(__name__)

router = APIRouter()

# ADR 009 L2: any subprocess/agent command is capped. Media work is slower than
# a plain CLI call, so the lab uses a 30 min ceiling instead of the 15 min default.
_SPAWN_TIMEOUT_S = 1800
# A podcast renders a full-length background video, which can take much longer.
_PODCAST_TIMEOUT_S = 7200

# Audio inputs are all listed: Video Lab merges them and builds podcasts from
# them. `video remove-silence` still cannot run on audio-only files.
AUDIO_EXTENSIONS = {".ogg", ".mp3", ".wav", ".m4a", ".flac", ".aac", ".opus"}
AUDIO_SUFFIXES = AUDIO_EXTENSIONS

STEP_SILENCE = STEP_NAMES.index("Remove silence")      # 0
STEP_TRANSCRIPT = STEP_NAMES.index("Extract transcript")  # 1

_MIME = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".m4v": "video/x-m4v",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
}

# Common to every profile, stored in profiles/_shared/webux/config.yaml.
DEFAULT_BACKGROUND_PATH = "~/Vidéos/Background"
DEFAULT_AD_IMAGES_PATH = "~/Images"
_BACKGROUND_CONFIG_KEY = "video_lab"

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
_ENGINE_LINE_RE = re.compile(r"--engine\s*\[([^\]]+)\]")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_AD_OVERLAY_POSITIONS = {
    "top-left", "top-center", "top-right",
    "middle-left", "middle-center", "middle-right",
    "bottom-left", "bottom-center", "bottom-right",
}
_AD_OVERLAY_EFFECTS = {"none", "box", "shadow", "band"}
_AD_OVERLAY_STYLES = {"normal", "bold", "italic", "bold-italic"}
_AD_FIT_MODES = {"resize", "crop", "pad"}
_AD_ASPECTS = {"16:9", "9:16"}


def _video() -> str:
    return shutil.which("video") or "video"


def _sound() -> str:
    return shutil.which("sound") or "sound"


# `video remove-silence --show-config` prints one effective-params line:
#   Rhythm params (threshold=-35dB tolerance=0.30s ... min_silence=150ms) [...]
# Parsing it keeps the lab's displayed defaults identical to what the CLI will
# actually use (config file > code defaults), without importing video-cli.
_RHYTHM_LINE_RE = re.compile(
    r"threshold=(-?\d+(?:\.\d+)?)dB.*?min_silence=(\d+(?:\.\d+)?)ms"
)


async def _effective_silence_defaults(profile: str | None) -> dict[str, float]:
    """Effective ``threshold`` / ``min_silence_duration`` for a profile.

    Empty dict when the CLI is unavailable or prints an unexpected format; the
    UI then falls back to a neutral "CLI default" placeholder.
    """
    env = os.environ.copy()
    if profile:
        env["FASTMARKET_PROFILE"] = profile
    try:
        proc = await asyncio.create_subprocess_exec(
            _video(), "remove-silence", "--show-config",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
    except Exception:
        return {}
    match = _RHYTHM_LINE_RE.search(out.decode(errors="replace"))
    if not match:
        return {}
    return {
        "threshold": float(match.group(1)),
        "min_silence_duration": float(match.group(2)),
    }



def _is_audio(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_SUFFIXES


def _meta_path(source: str | Path) -> Path:
    p = Path(source)
    return p.parent / f"{p.stem}-meta.json"


def _load_meta(source: str | Path) -> dict:
    try:
        path = _meta_path(source)
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _allowed_extensions(pub: dict) -> set[str]:
    raw = str(pub.get("video_extensions") or DEFAULT_VIDEO_EXTENSIONS)
    exts = {
        "." + part.strip().lstrip(".").lower()
        for part in raw.split(",")
        if part.strip()
    }
    return exts | AUDIO_EXTENSIONS


def _source_root(profile: str | None = None) -> Path:
    pub = _load_publish_cfg(profile)
    return Path(pub.get("video_source_path") or DEFAULT_VIDEO_SOURCE_PATH).expanduser().resolve()


def _validate_source(source: str, profile: str | None = None) -> Path:
    p = Path(source).expanduser().resolve()
    if not p.is_file():
        raise HTTPException(status_code=400, detail=f"File not found: {p}")
    root = _source_root(profile)
    _assert_path_safe(p, [root])
    pub = _load_publish_cfg(profile)
    allowed = _allowed_extensions(pub)
    if p.suffix.lower() not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type {p.suffix!r}; expected one of {sorted(allowed)}",
        )
    return p


# ── Background videos (common config, shared by every profile) ───────────────


def _webux_shared_config_path() -> Path:
    """``profiles/_shared/webux/config.yaml`` — the profile-independent config."""
    return get_tool_config_path("webux", profile=SHARED)


def _load_webux_shared_config() -> dict:
    path = _webux_shared_config_path()
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 - a broken shared config must not break the tab
        logger.warning(
            "video_lab_shared_config_unreadable", path=str(path), error=str(exc)
        )
        return {}
    return data if isinstance(data, dict) else {}


def _save_webux_shared_config(config: dict) -> None:
    path = _webux_shared_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.dump(config, default_flow_style=False, sort_keys=False),
        encoding="utf-8",
    )


def _background_path() -> str:
    """Effective background folder: common webux config, then the default."""
    try:
        cfg = load_tool_config("webux") or {}
        section = cfg.get(_BACKGROUND_CONFIG_KEY)
        if isinstance(section, dict) and section.get("background_path"):
            return str(section["background_path"])
    except Exception as exc:  # noqa: BLE001 - fall back to the default folder
        logger.warning("video_lab_background_config_unreadable", error=str(exc))
    return DEFAULT_BACKGROUND_PATH


def _background_root() -> Path:
    return Path(_background_path()).expanduser().resolve()


def _validate_background(source: str) -> Path:
    p = Path(source).expanduser().resolve()
    if not p.is_file():
        raise HTTPException(status_code=400, detail=f"Background video not found: {p}")
    _assert_path_safe(p, [_background_root()])
    if p.suffix.lower() in AUDIO_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail="Background must be a video file, not audio",
        )
    return p


def _background_extensions(profile: str | None = None) -> set[str]:
    # Backgrounds are read-only source material: accept the usual containers
    # even when the profile only publishes mp4/mkv.
    return (
        (_allowed_extensions(_load_publish_cfg(profile)) - AUDIO_SUFFIXES)
        | {".mp4", ".mkv", ".mov", ".webm", ".m4v"}
    )


# ── Advertisement builder (slideshow + TTS) ──────────────────────────────────


def _ad_images_path() -> str:
    """Effective advertisement image folder: webux config, then the default."""
    try:
        cfg = load_tool_config("webux") or {}
        section = cfg.get(_BACKGROUND_CONFIG_KEY)
        if isinstance(section, dict) and section.get("ad_images_path"):
            return str(section["ad_images_path"])
    except Exception as exc:  # noqa: BLE001 - fall back to the default folder
        logger.warning("video_lab_ad_images_config_unreadable", error=str(exc))
    return DEFAULT_AD_IMAGES_PATH


def _ad_images_root() -> Path:
    return Path(_ad_images_path()).expanduser().resolve()


def _validate_ad_image(source: str) -> Path:
    p = Path(source).expanduser().resolve()
    if not p.is_file():
        raise HTTPException(status_code=400, detail=f"Image not found: {p}")
    _assert_path_safe(p, [_ad_images_root()])
    if p.suffix.lower() not in _IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported image type {p.suffix!r}; expected {sorted(_IMAGE_EXTENSIONS)}",
        )
    return p


def _ad_dir(profile: str) -> Path:
    return get_tool_data_dir("webux", profile or resolve_profile()) / "ads"


def _ad_state_path(profile: str) -> Path:
    return _ad_dir(profile) / "draft.json"


def _ad_overlay_defaults(profile: str | None = None) -> dict[str, Any]:
    """YT-Thumbnail-style overlay defaults: publish panel, then image config."""
    old = os.environ.get("FASTMARKET_PROFILE")
    if profile:
        os.environ["FASTMARKET_PROFILE"] = profile
    pub: dict = {}
    image_cfg: dict = {}
    try:
        try:
            cfg = load_tool_config("youtube") or {}
            pub = ((cfg.get("youtube") or {}).get("publish") or {}) if isinstance(cfg, dict) else {}
        except Exception:
            pub = {}
        try:
            img = load_tool_config("image") or {}
            image_cfg = img.get("overlay", {}) if isinstance(img, dict) else {}
            if not isinstance(image_cfg, dict):
                image_cfg = {}
        except Exception:
            image_cfg = {}
    finally:
        if profile:
            if old is None:
                os.environ.pop("FASTMARKET_PROFILE", None)
            else:
                os.environ["FASTMARKET_PROFILE"] = old

    def pick(pub_key: str, img_key: str, default):
        value = pub.get(pub_key)
        if value in (None, "", 0):
            value = image_cfg.get(img_key, default)
        return value if value not in (None, "") else default

    def _as_int(value) -> int | None:
        if value in (None, ""):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    vpos = image_cfg.get("vpos", "bottom") or "bottom"
    hpos = image_cfg.get("hpos", "center") or "center"

    def _legacy_shift(value: int | None) -> int:
        if not value:
            return 0
        if vpos == "bottom" and value > 0:
            return 0
        if vpos == "top" and value < 0:
            return 0
        return value

    def offset_default(pub_key: str, legacy_pub_key: str, img_key: str, legacy_img_key: str) -> int:
        if pub_key in pub:
            value = _as_int(pub.get(pub_key))
            if value is not None:
                return value
        legacy = _as_int(pub.get(legacy_pub_key))
        if legacy:
            return _legacy_shift(legacy)
        if img_key in image_cfg:
            value = _as_int(image_cfg.get(img_key))
            if value is not None:
                return value
        legacy = _as_int(image_cfg.get(legacy_img_key))
        if legacy:
            return _legacy_shift(legacy)
        return 0
    return {
        "position": f"{vpos}-{hpos}",
        "font": str(image_cfg.get("font") or "Tomorrow"),
        "size": str(image_cfg.get("size") or "fit"),
        "fg": str(pick("thumbnail_overlay_fg", "fg", "blue")),
        "bg": str(pick("thumbnail_overlay_bg", "bg", "light green")),
        "effect": str(pick("thumbnail_overlay_effect", "effect", "band")),
        "style": str(image_cfg.get("style") or "normal"),
        "band_size": int(pick("thumbnail_overlay_band_size", "band_size", 8) or 8),
        "size_pct": float(pick("thumbnail_overlay_size_pct", "size_pct", 100) or 100),
        "offset_text": offset_default(
            "thumbnail_overlay_offset_text", "thumbnail_overlay_offset",
            "offset_text_pct", "offset_pct",
        ),
        "offset_band": offset_default(
            "thumbnail_overlay_offset_band", "thumbnail_overlay_offset",
            "offset_band_pct", "offset_pct",
        ),
    }


def _ad_default_draft(profile: str | None = None) -> dict[str, Any]:
    return {
        "text": "",
        "engine": "",
        "voice": "",
        "language": "",
        "speed": None,
        "accelerate": None,
        "images": [],
        "durations": [],
        "aspect": "16:9",
        "fit": "resize",
        "fps": 30,
        "overlay_title": "",
        "overlay_subtitle": "",
        "overlay": _ad_overlay_defaults(profile),
        "output": "",
        "last_output": "",
        "last_voice": "",
        "last_error": "",
        "updated_at": None,
    }


def _load_ad_draft(profile: str) -> dict[str, Any]:
    draft = _ad_default_draft(profile)
    path = _ad_state_path(profile)
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - a corrupt draft must not break the tab
            logger.warning("video_lab_ad_draft_unreadable", path=str(path), error=str(exc))
            saved = {}
        if isinstance(saved, dict):
            for key, value in saved.items():
                if key == "overlay" and isinstance(value, dict):
                    merged = dict(draft["overlay"])
                    merged.update(value)
                    legacy = value.get("offset")
                    if legacy not in (None, ""):
                        if "offset_text" not in value:
                            merged["offset_text"] = legacy
                        if "offset_band" not in value:
                            merged["offset_band"] = legacy
                    draft["overlay"] = merged
                else:
                    draft[key] = value
    return draft


def _write_ad_draft(profile: str, draft: dict[str, Any]) -> dict[str, Any]:
    merged = _load_ad_draft(profile)
    for key, value in draft.items():
        if key == "overlay" and isinstance(value, dict):
            overlay = dict(merged.get("overlay") or {})
            overlay.update(value)
            merged["overlay"] = overlay
        elif key in _AD_DRAFT_KEYS:
            merged[key] = value
    merged["updated_at"] = time.time()
    path = _ad_state_path(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return merged


_AD_DRAFT_KEYS = {
    "text", "engine", "voice", "language", "speed", "accelerate",
    "images", "durations", "aspect", "fit", "fps",
    "overlay_title", "overlay_subtitle", "overlay", "output",
    "last_output", "last_voice", "last_error",
}


async def _sound_engines() -> list[str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            _sound(), "speak", "--help",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    match = _ENGINE_LINE_RE.search(_ANSI_RE.sub("", out.decode(errors="replace")))
    if not match:
        return []
    return [e for e in match.group(1).split("|") if e]


def _sound_default_engine(profile: str | None = None) -> str:
    old = os.environ.get("FASTMARKET_PROFILE")
    if profile:
        os.environ["FASTMARKET_PROFILE"] = profile
    try:
        cfg = load_tool_config("sound") or {}
        return str(cfg.get("default_engine") or "") if isinstance(cfg, dict) else ""
    except Exception:
        return ""
    finally:
        if profile:
            if old is None:
                os.environ.pop("FASTMARKET_PROFILE", None)
            else:
                os.environ["FASTMARKET_PROFILE"] = old


def _ad_tts_key(profile: str, req: "AdRequest") -> str:
    payload = {
        "profile": profile,
        "text": (req.text or "").strip(),
        "engine": (req.engine or "").strip(),
        "voice": (req.voice or "").strip(),
        "language": (req.language or "").strip(),
        "speed": req.speed,
        "accelerate": req.accelerate,
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ── Job model ────────────────────────────────────────────────────────────────


@dataclass
class LabStep:
    name: str
    status: str = "pending"
    output: str = ""
    start_time: float | None = None
    end_time: float | None = None


@dataclass
class LabJob:
    job_id: str
    source: str
    profile: str
    language: str
    model: str
    transcript_engine: str = "local"
    use_modal: bool = True
    do_remove_silence: bool = False
    do_extract_subtitles: bool = False
    do_extract_json: bool = False
    do_extract_txt: bool = False
    silence_threshold: float | None = None
    silence_min_duration: float | None = None
    steps: list[LabStep] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    completed_steps: set[int] = field(default_factory=set)
    operations: list[str] = field(default_factory=list)
    status: str = "running"
    error: str = ""
    meta_path: str = ""
    local_only_transcription: bool = False
    duration_seconds: float | None = None
    transcript_text: str = ""
    final_file: str = ""
    start_time: float = field(default_factory=time.time)
    end_time: float | None = None
    source_duration: float | None = None
    silenced_duration: float | None = None
    # "lab" (silence/subtitles), "merge" (stream-copy concat), "podcast"
    # (audio merge + silence removal + background loop), "audio" (same chain
    # but encodes OGG). These command jobs run one CLI command and never touch
    # the shared short_publish meta log.
    kind: str = "lab"
    sources: list[str] = field(default_factory=list)
    background: str = ""
    output: str = ""

    def to_dict(self) -> dict[str, Any]:
        now = time.time()
        return {
            "job_id": self.job_id,
            "source": self.source,
            "status": self.status,
            "error": self.error,
            "kind": self.kind,
            "sources": self.sources,
            "background": self.background,
            "output": self.output,
            "profile": self.profile,
            "language": self.language,
            "model": self.model,
            "transcript_engine": self.transcript_engine,
            "do_remove_silence": self.do_remove_silence,
            "do_extract_subtitles": self.do_extract_subtitles,
            "do_extract_json": self.do_extract_json,
            "do_extract_txt": self.do_extract_txt,
            "silence_threshold": self.silence_threshold,
            "silence_min_duration": self.silence_min_duration,
            "use_modal": self.use_modal,
            "local_only_transcription": self.local_only_transcription,
            "operations": self.operations,
            "files": self.files,
            "meta_path": self.meta_path,
            "duration_seconds": self.duration_seconds,
            "source_duration": self.source_duration,
            "silenced_duration": self.silenced_duration,
            "elapsed_seconds": round((self.end_time or now) - self.start_time, 1),
            "steps": [
                {
                    "name": step.name,
                    "status": step.status,
                    "output": step.output,
                    "elapsed_seconds": (
                        round(step.end_time - step.start_time, 1)
                        if step.start_time and step.end_time
                        else round(now - step.start_time, 1) if step.start_time
                        else None
                    ),
                }
                for step in self.steps
            ],
        }


_jobs: dict[str, LabJob] = {}


def _is_busy() -> bool:
    """Cheap, side-effect-free busy probe for ``GET /api/system/busy``.

    One lab operation at a time (silence/transcripts, merge or podcast): two
    runs would race on ``FASTMARKET_PROFILE`` and on the shared
    ``<stem>-meta.json``.
    """
    return any(job.status == "running" for job in _jobs.values())


# ── Meta log (shared with short_publish) ─────────────────────────────────────


def _write_meta(job: LabJob, *, final: bool) -> Path:
    """Merge this run into ``<stem>-meta.json`` and write it atomically.

    ``final=False`` is the per-step checkpoint: it records files and completed
    steps but leaves ``video_lab`` untouched, so one run produces one history
    entry. ``final=True`` appends the run to ``video_lab.runs``.
    """
    path = _meta_path(job.source)
    existing = _load_meta(job.source)

    files = dict(existing.get("files") or {})
    files.update({key: value for key, value in job.files.items() if value})
    existing_completed = existing.get("completed_steps")
    completed = set(existing_completed) if isinstance(existing_completed, list) else set()
    completed |= set(job.completed_steps)

    meta: dict[str, Any] = dict(existing)
    meta["source"] = job.source
    meta["files"] = files
    meta["completed_steps"] = sorted(completed)
    if job.profile:
        meta["profile"] = job.profile
    # What this run actually chose. do_burn_subtitles / subtitle_position are
    # short_publish's own run-form choices and are deliberately left untouched.
    meta["do_remove_silence"] = bool(job.do_remove_silence)
    meta["use_modal"] = bool(job.use_modal)
    if job.transcript_text:
        meta["transcript_text"] = job.transcript_text

    if final:
        lab = dict(existing.get("video_lab") or {})
        runs = [run for run in (lab.get("runs") or []) if isinstance(run, dict)]
        entry: dict[str, Any] = {
            "at": time.time(),
            "status": "done" if job.status == "done" else "error",
            "operations": job.operations,
            "outputs": {key: value for key, value in job.files.items() if value},
            "language": job.language,
            "model": job.model,
            "transcript_engine": job.transcript_engine,
            "use_modal": job.use_modal,
            "local_only_transcription": job.local_only_transcription,
            "duration_seconds": job.duration_seconds,
        }
        if job.do_remove_silence:
            entry["remove_silence"] = {
                "threshold_db": job.silence_threshold,
                "min_silence_duration_ms": job.silence_min_duration,
            }
        if job.error:
            entry["error"] = job.error
        runs.insert(0, entry)
        meta["video_lab"] = {
            "updated_at": time.time(),
            "last_status": entry["status"],
            "operations": job.operations,
            "outputs": entry["outputs"],
            "runs": runs[:20],
        }

    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


# ── Subprocess helpers ───────────────────────────────────────────────────────


def _job_env(job: LabJob) -> dict[str, str]:
    env = os.environ.copy()
    if job.profile:
        env["FASTMARKET_PROFILE"] = job.profile
    return env


def _tail(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


# Long media jobs print progress with '\r' and no '\n' (ffmpeg/MoviePy). Keep the
# streamed console bounded instead of growing it for the whole run.
_MAX_STEP_OUTPUT = 200_000


def _append_output(step: LabStep, prefix: str, text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    if step.output:
        step.output += "\n"
    step.output += f"{prefix}{text}"
    if len(step.output) > _MAX_STEP_OUTPUT:
        step.output = step.output[-_MAX_STEP_OUTPUT:]


async def _run_step(
    job: LabJob, step: LabStep, cmd: list[str], timeout: int | None = None
) -> int:
    """Run one CLI command, streaming both streams into the step output."""
    limit = timeout or _SPAWN_TIMEOUT_S
    step.start_time = time.time()
    step.status = "running"
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_job_env(job),
        )
    except FileNotFoundError as exc:
        raise RuntimeError("video CLI not found in PATH") from exc

    async def _stream(stream, prefix: str) -> None:
        # ffmpeg/MoviePy progress lines end with '\r', not '\n'. Reading them
        # with StreamReader.readline() buffers the entire run in asyncio's
        # 64 KiB StreamReader and then raises
        # "ValueError: Separator is not found, and chunk exceed the limit".
        # Read raw chunks and split on both separators instead.
        pending = ""
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            parts = re.split(r"[\r\n]", pending + chunk.decode(errors="replace"))
            pending = parts.pop()
            for line in parts:
                _append_output(step, prefix, line)
            if len(pending) > _MAX_STEP_OUTPUT:
                _append_output(step, prefix, pending)
                pending = ""
        if pending:
            _append_output(step, prefix, pending)

    try:
        await asyncio.wait_for(
            asyncio.gather(_stream(proc.stdout, ""), _stream(proc.stderr, "[err] "), proc.wait()),
            timeout=limit,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        step.output += f"\n[error] killed after {limit}s"
        return 124
    return proc.returncode or 0


async def _finish_step(step: LabStep, rc: int, expected: list[Path]) -> None:
    if rc != 0:
        step.status = "error"
        step.end_time = time.time()
        raise RuntimeError(
            f"{step.name} failed (exit {rc}): {_tail(step.output)}"
        )
    missing = [str(path) for path in expected if not path.exists()]
    if missing:
        step.status = "error"
        step.end_time = time.time()
        raise RuntimeError(f"{step.name} produced no output: {', '.join(missing)}")
    step.status = "done"
    step.end_time = time.time()


# ── Runner ───────────────────────────────────────────────────────────────────


async def _run_job(job: LabJob) -> None:
    try:
        await _run_job_core(job)
        job.status = "done"
    except Exception as exc:  # noqa: BLE001 - surfaced in the UI + meta log
        job.status = "error"
        job.error = f"{type(exc).__name__}: {exc}"
        running = next((step for step in job.steps if step.status == "running"), None)
        if running:
            running.status = "error"
            running.end_time = time.time()
            running.output = (running.output + f"\n[error] {job.error}").strip()
    finally:
        job.end_time = time.time()
        try:
            final = Path(job.final_file or job.source)
            if final.exists():
                job.duration_seconds = await _get_video_duration_cli(str(final))
            job.meta_path = str(_write_meta(job, final=True))
        except Exception:
            pass


async def _run_command_job(
    job: LabJob, cmd: list[str], out_path: Path, timeout: int
) -> None:
    """Run one CLI command for a merge/podcast job.

    These jobs produce a brand-new source file: they deliberately never call
    ``_write_meta``. A meta log here would mark ``do_remove_silence`` on a file
    short_publish has never processed, and hide the output from the file lists.
    """
    step = job.steps[0]
    try:
        rc = await _run_step(job, step, cmd, timeout=timeout)
        await _finish_step(step, rc, [out_path])
        job.status = "done"
    except Exception as exc:  # noqa: BLE001 - surfaced in the UI
        job.status = "error"
        job.error = f"{type(exc).__name__}: {exc}"
        if step.status == "running":
            step.status = "error"
            step.end_time = time.time()
            step.output = (step.output + f"\n[error] {job.error}").strip()
    finally:
        job.end_time = time.time()
        try:
            if out_path.exists():
                job.duration_seconds = await _get_video_duration_cli(str(out_path))
        except Exception:
            pass


async def _run_job_core(job: LabJob) -> None:
    source = Path(job.source)
    current = str(source)
    job.final_file = current
    step_index = 0
    # Capture source duration before any processing
    job.source_duration = await _get_video_duration_cli(current)

    if job.do_remove_silence:
        step = job.steps[step_index]
        step_index += 1
        out_path = source.parent / f"{source.stem}_nosilence.mp4"
        out_path.unlink(missing_ok=True)
        cmd = [_video(), "remove-silence", current, "-o", str(out_path)]
        if job.silence_threshold is not None:
            cmd += ["--threshold", f"{job.silence_threshold:g}"]
        if job.silence_min_duration is not None:
            cmd += ["--min-silence-duration", f"{job.silence_min_duration:g}"]
        if job.use_modal:
            cmd.append("--modal")
        rc = await _run_step(job, step, cmd)
        await _finish_step(step, rc, [out_path])
        # Capture silenced video duration
        job.silenced_duration = await _get_video_duration_cli(str(out_path))
        # Add min:sec format to step output
        if job.silenced_duration:
            mins = int(job.silenced_duration // 60)
            secs = int(job.silenced_duration % 60)
            step.output += f"\n⏱ Silenced: {job.silenced_duration:.0f}s ≈ {mins}:{secs:02d}"
        current = str(out_path)
        job.final_file = current
        job.files["no_silence"] = str(out_path)
        job.completed_steps.add(STEP_SILENCE)
        _write_meta(job, final=False)

    if job.do_extract_subtitles or job.do_extract_json or job.do_extract_txt:
        step = job.steps[step_index]
        step_index += 1

        base = source.parent / source.stem
        ass_path = Path(str(base) + ".ass")
        json_path = Path(str(base) + ".json")
        txt_path = Path(str(base) + "_transcript.txt")

        formats = []
        if job.do_extract_subtitles:
            formats.append("ass")
        if job.do_extract_txt:
            formats.append("txt")
        if job.do_extract_json:
            formats.append("json")
        multi = len(formats) > 1

        # JSON and multi-format runs are local-only in the video CLI. Groq on
        # Modal is implemented for ASS only, so a Groq TXT/JSON run must stay
        # local too, otherwise Modal would silently use faster-whisper.
        groq_modal_unsupported = job.transcript_engine == "groq" and formats != ["ass"]
        job.local_only_transcription = (
            "json" in formats or multi or groq_modal_unsupported
        )
        # Multi-format runs use -o as a base path: <stem>.ass gives <stem>.ass /
        # <stem>.txt / <stem>.json. A single format keeps its exact path.
        if multi or job.do_extract_subtitles:
            output_arg = ass_path
        elif job.do_extract_txt:
            output_arg = txt_path
        else:
            output_arg = json_path

        cmd = [
            _video(), "extract-transcript", current,
            "-o", str(output_arg),
            "-f", ",".join(formats),
            "-l", job.language,
            "-m", job.model,
        ]
        if job.transcript_engine == "groq":
            cmd.append("--use-groq")
        elif job.transcript_engine == "tinyasr":
            cmd.extend(["--engine", "tinyasr"])
        if job.use_modal and not job.local_only_transcription:
            cmd.append("--modal")
        elif job.use_modal and job.local_only_transcription:
            step.output = (
                "ℹ This transcription is local-only (JSON / multi-format, or "
                "Groq outside ASS) — Modal ignored.\n"
            )

        # A multi-format run writes <stem>.txt; the canonical sidecar short_publish
        # and the transcript discovery read is <stem>_transcript.txt.
        raw_txt = Path(str(base) + ".txt") if multi else txt_path
        expected = []
        if job.do_extract_subtitles:
            expected.append(ass_path)
        if job.do_extract_txt:
            expected.append(raw_txt)
        if job.do_extract_json:
            expected.append(json_path)
        # Remove stale artifacts so a failed run cannot look successful.
        for path in expected:
            path.unlink(missing_ok=True)

        rc = await _run_step(job, step, cmd)
        await _finish_step(step, rc, expected)

        if job.do_extract_txt:
            if raw_txt != txt_path:
                os.replace(raw_txt, txt_path)
            job.files["transcript_txt"] = str(txt_path)
        if job.do_extract_subtitles:
            job.files["transcript"] = str(ass_path)
            # Step 1 of short_publish = "Extract transcript" (ASS + plain text).
            # TXT-only / JSON-only runs must NOT mark it: short_publish's resume
            # would then skip transcription and later fail without an ASS file.
            job.completed_steps.add(STEP_TRANSCRIPT)
            if not job.do_extract_txt:
                txt_path.write_text(_ass_to_plain_text(str(ass_path)), encoding="utf-8")
                job.files["transcript_txt"] = str(txt_path)
        if job.do_extract_json:
            job.files["transcript_json"] = str(json_path)
        if job.files.get("transcript_txt"):
            job.transcript_text = Path(job.files["transcript_txt"]).read_text(encoding="utf-8")
        _write_meta(job, final=False)


# ── API: config, files, preview, meta ───────────────────────────────────────


@router.get("/profiles")
async def list_profiles():
    base = get_profiles_config_base()
    names = []
    if base.exists():
        names = sorted(p.name for p in base.iterdir() if p.is_dir())
    return {"profiles": names, "active": resolve_profile()}


@router.get("/config")
async def get_config(profile: str | None = Query(default=None)):
    if not profile:
        profile = resolve_profile()
    pub = _load_publish_cfg(profile)
    return {
        "video_source_path": pub.get("video_source_path") or DEFAULT_VIDEO_SOURCE_PATH,
        "video_extensions": pub.get("video_extensions") or DEFAULT_VIDEO_EXTENSIONS,
        "audio_extensions": ",".join(sorted(AUDIO_EXTENSIONS)),
        "language": pub.get("language", "fr"),
        "model": pub.get("model", "medium"),
        "transcript_mode": pub.get("transcript_mode", "normal"),
        "silence_defaults": await _effective_silence_defaults(profile),
        "background_path": _background_path(),
        "background_root": str(_background_root()),
        "ad_images_path": _ad_images_path(),
        "ad_images_root": str(_ad_images_root()),
    }


class ConfigRequest(BaseModel):
    background_path: str | None = None
    ad_images_path: str | None = None


@router.post("/config")
async def save_config(req: ConfigRequest):
    """Persist the background / ad image folders in the _shared (all-profile) config.

    Only ``video_lab`` keys are touched, so profile themes and every other
    webux setting written to that file are preserved.
    """
    config = _load_webux_shared_config()
    section = config.get(_BACKGROUND_CONFIG_KEY)
    section = dict(section) if isinstance(section, dict) else {}
    if req.background_path is not None:
        section["background_path"] = (req.background_path or "").strip() or DEFAULT_BACKGROUND_PATH
    if req.ad_images_path is not None:
        section["ad_images_path"] = (req.ad_images_path or "").strip() or DEFAULT_AD_IMAGES_PATH
    config[_BACKGROUND_CONFIG_KEY] = section
    try:
        _save_webux_shared_config(config)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save config: {exc}") from exc
    background = section.get("background_path") or DEFAULT_BACKGROUND_PATH
    ad_images = section.get("ad_images_path") or DEFAULT_AD_IMAGES_PATH
    return {
        "ok": True,
        "background_path": background,
        "background_root": str(Path(background).expanduser().resolve()),
        "ad_images_path": ad_images,
        "ad_images_root": str(Path(ad_images).expanduser().resolve()),
    }


class SilenceDefaultsRequest(BaseModel):
    threshold: float
    min_silence_duration: float
    profile: str = ""


@router.post("/silence-defaults")
async def save_silence_defaults(req: SilenceDefaultsRequest):
    """Save the UI silence values as the profile's ``video`` config defaults.

    Only ``remove_silence.threshold`` and ``remove_silence.min_silence_duration``
    are written, preserving every other key in that section and in the file.
    short_publish reads the same config, so the next publish run uses them too.
    """
    profile = (req.profile or resolve_profile()).strip()
    if not profile or "/" in profile or "\\" in profile or ".." in profile:
        raise HTTPException(status_code=400, detail=f"Invalid profile {profile!r}")
    if req.min_silence_duration < 0:
        raise HTTPException(
            status_code=400,
            detail="Min silence duration must be a number >= 0.",
        )
    path = get_tool_config_path("video", profile=profile)
    config: dict = {}
    if path.exists():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Invalid YAML in {path}: {exc}",
            ) from exc
        if not isinstance(loaded, dict):
            raise HTTPException(
                status_code=500,
                detail=f"{path} must be a YAML mapping",
            )
        config = loaded
    section = config.get("remove_silence")
    section = dict(section) if isinstance(section, dict) else {}
    section["threshold"] = float(req.threshold)
    section["min_silence_duration"] = float(req.min_silence_duration)
    config["remove_silence"] = section
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.dump(config, default_flow_style=False, sort_keys=False),
            encoding="utf-8",
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save config: {exc}") from exc
    defaults = await _effective_silence_defaults(profile)
    if not defaults:
        defaults = {
            "threshold": float(req.threshold),
            "min_silence_duration": float(req.min_silence_duration),
        }
    return {"ok": True, "profile": profile, "silence_defaults": defaults}


def _meta_summary(meta: dict) -> dict[str, Any]:
    files = meta.get("files") or {}
    lab = meta.get("video_lab") or {}
    lab_outputs = lab.get("outputs") if isinstance(lab.get("outputs"), dict) else {}
    completed_raw = meta.get("completed_steps")
    completed = set(completed_raw) if isinstance(completed_raw, list) else set()

    def _exists(value: Any) -> bool:
        return bool(value) and Path(str(value)).expanduser().exists()

    json_path = files.get("transcript_json") or lab_outputs.get("transcript_json")
    return {
        "has_meta": bool(meta),
        "remove_silence": STEP_SILENCE in completed,
        "subtitles": STEP_TRANSCRIPT in completed and _exists(files.get("transcript")),
        "json": _exists(json_path),
        "transcript": _exists(files.get("transcript_txt")),
    }


@router.get("/list-files")
async def list_files(
    path: str | None = Query(default=None),
    profile: str | None = Query(default=None),
    include_all: bool = Query(default=False, alias="all"),
):
    if not profile:
        profile = resolve_profile()
    pub = _load_publish_cfg(profile)
    raw_path = path or pub.get("video_source_path") or DEFAULT_VIDEO_SOURCE_PATH
    directory = Path(raw_path).expanduser().resolve()
    _assert_path_safe(directory, [_source_root(profile)])
    if not directory.is_dir():
        return {"files": [], "error": f"Directory not found: {raw_path}"}

    exts = _allowed_extensions(pub)

    # Hide files produced by either pipeline (short_publish or Video Lab),
    # unless the caller explicitly asks for every media file: an already
    # processed output (e.g. *_nosilence.mp4) is still a valid podcast input.
    produced: set[str] = set()
    if not include_all:
        for meta_file in directory.glob("*-meta.json"):
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            for value in (meta.get("files") or {}).values():
                if value:
                    produced.add(str(Path(str(value)).expanduser().resolve()))

    entries = []
    for file in directory.iterdir():
        if not file.is_file() or file.suffix.lower() not in exts:
            continue
        if not include_all:
            if _INTERMEDIATE_RE.search(file.stem) or is_no_signature_source(file):
                continue
            if str(file.resolve()) in produced:
                continue
        entries.append(file)
    entries.sort(key=lambda f: f.stat().st_mtime, reverse=True)

    files = []
    for file in entries:
        files.append(
            {
                "name": file.name,
                "path": str(file),
                "mtime": file.stat().st_mtime,
                "duration": await _get_video_duration_cli(str(file)),
                "kind": "audio" if _is_audio(file) else "video",
                "processed": _meta_summary(_load_meta(file)),
            }
        )
    return {"files": files, "source_path": str(directory)}


@router.get("/list-backgrounds")
async def list_backgrounds(profile: str | None = Query(default=None)):
    """List silent background videos from the shared background folder."""
    if not profile:
        profile = resolve_profile()
    root = _background_root()
    if not root.is_dir():
        return {
            "files": [],
            "source_path": str(root),
            "error": f"Background folder not found: {root}",
        }
    exts = _background_extensions(profile)
    entries = []
    for file in root.iterdir():
        if not file.is_file() or file.suffix.lower() not in exts:
            continue
        try:
            resolved = file.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue  # symlink escaping the background root
        entries.append(file)
    entries.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    files = [
        {
            "name": file.name,
            "path": str(file),
            "mtime": file.stat().st_mtime,
            "duration": await _get_video_duration_cli(str(file)),
            "kind": "video",
        }
        for file in entries
    ]
    return {"files": files, "source_path": str(root)}


@router.get("/meta")
async def get_meta(file: str = Query(...), profile: str | None = Query(default=None)):
    if not profile:
        profile = resolve_profile()
    path = Path(file).expanduser().resolve()
    _assert_path_safe(path, [_source_root(profile)])
    meta = _load_meta(path)
    meta_file = _meta_path(path)
    return {
        "meta": meta,
        "meta_path": str(meta_file) if meta_file.exists() else "",
        "processed": _meta_summary(meta),
    }


@router.get("/preview")
async def preview(
    file: str = Query(...),
    scope: str = Query(default="source"),
    profile: str | None = Query(default=None),
):
    if not profile:
        profile = resolve_profile()
    path = Path(file).expanduser().resolve()
    if scope == "background":
        roots = [_background_root()]
    elif scope == "images":
        roots = [_ad_images_root()]
    elif scope == "ad":
        roots = [_ad_dir(profile)]
    else:
        roots = [_source_root(profile)]
    _assert_path_safe(path, roots)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    mime = _MIME.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        str(path),
        media_type=mime,
        headers={"Cache-Control": "no-store"},
    )


# ── API: start + status ─────────────────────────────────────────────────────


class StartRequest(BaseModel):
    source: str
    do_remove_silence: bool = True
    do_extract_subtitles: bool = True
    do_extract_json: bool = False
    do_extract_txt: bool = False
    transcript_engine: str = "local"
    use_modal: bool = True
    language: str = ""
    model: str = ""
    profile: str = ""
    # Optional per-run overrides of the video config's remove_silence values.
    # None means "let the CLI use its effective default" (config file > code).
    silence_threshold: float | None = None
    silence_min_duration: float | None = None


def _build_steps(req: StartRequest) -> list[LabStep]:
    steps: list[LabStep] = []
    if req.do_remove_silence:
        label = "Remove silence"
        bits = []
        if req.silence_threshold is not None:
            bits.append(f"threshold {req.silence_threshold:g} dB")
        if req.silence_min_duration is not None:
            bits.append(f"min {req.silence_min_duration:g} ms")
        if bits:
            label += " (" + ", ".join(bits) + ")"
        steps.append(LabStep(label))
    formats = []
    if req.do_extract_subtitles:
        formats.append("ASS")
    if req.do_extract_txt:
        formats.append("TXT")
    if req.do_extract_json:
        formats.append("JSON")
    if formats:
        label = f"Extract subtitles ({' + '.join(formats)})"
        if req.transcript_engine == "groq":
            label += " · Groq"
        elif req.transcript_engine == "tinyasr":
            label += " · TinyASR"
        steps.append(LabStep(label))
    return steps


def _operations(req: StartRequest) -> list[str]:
    operations = []
    if req.do_remove_silence:
        operations.append("remove_silence")
    if req.do_extract_subtitles:
        operations.append("extract_subtitles")
    if req.do_extract_json:
        operations.append("extract_json")
    if req.do_extract_txt:
        operations.append("extract_txt")
    return operations


@router.post("/start")
async def start(req: StartRequest):
    profile = req.profile or resolve_profile()
    source = _validate_source(req.source, profile)

    engine = (req.transcript_engine or "local").strip().lower()
    if engine not in ("local", "groq", "tinyasr"):
        raise HTTPException(
            status_code=400,
            detail=f"Unknown transcript engine {req.transcript_engine!r}; expected 'local', 'groq' or 'tinyasr'",
        )
    operations = _operations(req)
    if not operations:
        raise HTTPException(status_code=400, detail="Select at least one operation")
    if _is_audio(source) and req.do_remove_silence:
        raise HTTPException(
            status_code=400,
            detail="Remove silence is not supported for audio-only files; "
                   "uncheck it or pick a video.",
        )
    if _is_busy():
        raise HTTPException(status_code=409, detail="A Video Lab job is already running")

    pub = _load_publish_cfg(profile)
    job = LabJob(
        job_id=str(uuid.uuid4()),
        source=str(source),
        profile=profile,
        language=req.language or str(pub.get("language", "fr")),
        model=req.model or str(pub.get("model", "medium")),
        transcript_engine=engine,
        use_modal=req.use_modal,
        do_remove_silence=req.do_remove_silence,
        do_extract_subtitles=req.do_extract_subtitles,
        do_extract_json=req.do_extract_json,
        do_extract_txt=req.do_extract_txt,
        silence_threshold=req.silence_threshold,
        silence_min_duration=req.silence_min_duration,
        steps=_build_steps(req),
        operations=operations,
    )
    _jobs[job.job_id] = job
    asyncio.create_task(_run_job(job))
    return {"job_id": job.job_id}


@router.get("/status/{job_id}")
async def status(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        # Terminal answer so a browser never polls a 404 forever after a restart.
        return {
            "job_id": job_id,
            "status": "done",
            "gone": True,
            "steps": [],
            "files": {},
            "meta_path": "",
            "error": "",
            "operations": [],
        }
    return job.to_dict()


# ── API: merge + podcast ────────────────────────────────────────────────────


class MergeRequest(BaseModel):
    sources: list[str]
    output: str = ""
    profile: str = ""


class PodcastRequest(BaseModel):
    sources: list[str]
    background: str
    output: str = ""
    do_remove_silence: bool = True
    threshold: float | None = None
    min_silence_duration: float | None = None
    profile: str = ""


class ExtractAudioRequest(BaseModel):
    sources: list[str]
    output: str = ""
    do_remove_silence: bool = True
    threshold: float | None = None
    min_silence_duration: float | None = None
    profile: str = ""


def _validate_clip_list(
    sources: list[str],
    profile: str,
    *,
    min_count: int = 2,
) -> list[Path]:
    """Validate an ordered clip list: inside the source root, same format.

    The suffix check also fixes the kind: video and audio extensions are
    disjoint, so a run is either all-video or all-audio. Merge rejects a mixed
    kind defensively; podcast and extract-audio accept both (a video file is
    used as its audio track).
    """
    if len(sources) < min_count:
        raise HTTPException(
            status_code=400,
            detail=f"Select at least {min_count} file(s) for this operation",
        )
    resolved: list[Path] = []
    seen: set[str] = set()
    for raw in sources:
        path = _validate_source(raw, profile)
        key = str(path)
        if key in seen:
            raise HTTPException(status_code=400, detail=f"Duplicate file: {path.name}")
        seen.add(key)
        resolved.append(path)

    kinds = {_is_audio(path) for path in resolved}
    if len(kinds) > 1:
        raise HTTPException(
            status_code=400, detail="Do not mix audio and video files in one run"
        )

    suffixes = {path.suffix.lower() for path in resolved}
    if len(suffixes) > 1:
        raise HTTPException(
            status_code=400,
            detail="All clips in a run must share one format, got "
                   + ", ".join(sorted(suffixes)),
        )
    return resolved


def _resolve_output(
    root: Path, name: str, default_stem: str, suffix: str
) -> Path:
    """Resolve a user-typed output name to a free file inside the source root."""
    raw = (name or "").strip()
    if raw:
        candidate = Path(raw)
        if candidate.name != raw or raw in (".", ".."):
            raise HTTPException(
                status_code=400,
                detail="Output name must be a file name, not a path",
            )
        stem = candidate.stem if candidate.suffix else candidate.name
    else:
        stem = default_stem
    stem = stem.strip() or default_stem

    path = root / f"{stem}{suffix}"
    counter = 2
    while path.exists():
        path = root / f"{stem} ({counter}){suffix}"
        counter += 1
    _assert_path_safe(path, [root])
    return path


@router.post("/merge")
async def merge(req: MergeRequest):
    profile = req.profile or resolve_profile()
    if _is_busy():
        raise HTTPException(status_code=409, detail="A Video Lab job is already running")
    clips = _validate_clip_list(req.sources, profile)
    root = _source_root(profile)
    first = clips[0]
    out = _resolve_output(root, req.output, f"{first.stem}_merged", first.suffix.lower())

    pub = _load_publish_cfg(profile)
    job = LabJob(
        job_id=str(uuid.uuid4()),
        source=str(first),
        profile=profile,
        language=str(pub.get("language", "fr")),
        model=str(pub.get("model", "medium")),
        kind="merge",
        sources=[str(path) for path in clips],
        output=str(out),
        steps=[LabStep(f"Merge {len(clips)} clips (stream copy)")],
        operations=["merge"],
    )
    job.files["merge"] = str(out)
    _jobs[job.job_id] = job
    cmd = [_video(), "concat", "--copy", "-o", str(out), *[str(path) for path in clips]]
    asyncio.create_task(
        _run_command_job(job, cmd, out, timeout=_SPAWN_TIMEOUT_S)
    )
    return {"job_id": job.job_id, "output": str(out)}


@router.post("/podcast")
async def podcast(req: PodcastRequest):
    profile = req.profile or resolve_profile()
    if _is_busy():
        raise HTTPException(status_code=409, detail="A Video Lab job is already running")
    clips = _validate_clip_list(req.sources, profile, min_count=1)
    background = _validate_background(req.background)
    root = _source_root(profile)
    out = _resolve_output(root, req.output, f"{clips[0].stem}_podcast", ".mp4")

    cmd = [_video(), "podcast", "-o", str(out), "--background", str(background)]
    if not req.do_remove_silence:
        cmd.append("--no-remove-silence")
    if req.threshold is not None:
        cmd += ["--threshold", f"{req.threshold:g}"]
    if req.min_silence_duration is not None:
        cmd += ["--min-silence-duration", f"{req.min_silence_duration:g}"]
    cmd += [str(path) for path in clips]

    pub = _load_publish_cfg(profile)
    job = LabJob(
        job_id=str(uuid.uuid4()),
        source=str(clips[0]),
        profile=profile,
        language=str(pub.get("language", "fr")),
        model=str(pub.get("model", "medium")),
        kind="podcast",
        sources=[str(path) for path in clips],
        background=str(background),
        output=str(out),
        do_remove_silence=req.do_remove_silence,
        silence_threshold=req.threshold,
        silence_min_duration=req.min_silence_duration,
        steps=[LabStep("Build podcast (merge → silence → background)")],
        operations=["podcast"],
    )
    job.files["podcast"] = str(out)
    _jobs[job.job_id] = job
    asyncio.create_task(
        _run_command_job(job, cmd, out, timeout=_PODCAST_TIMEOUT_S)
    )
    return {"job_id": job.job_id, "output": str(out)}


@router.post("/extract-audio")
async def extract_audio(req: ExtractAudioRequest):
    """Extract the audio of the queued clips to OGG, optionally trimmed.

    Video inputs (e.g. OBS recordings) are accepted: the video track is
    ignored and only the audio stream is used.
    """
    profile = req.profile or resolve_profile()
    if _is_busy():
        raise HTTPException(status_code=409, detail="A Video Lab job is already running")
    clips = _validate_clip_list(req.sources, profile, min_count=1)
    root = _source_root(profile)
    out = _resolve_output(root, req.output, f"{clips[0].stem}_audio", ".ogg")

    cmd = [_video(), "extract-audio", "-o", str(out)]
    if not req.do_remove_silence:
        cmd.append("--no-remove-silence")
    if req.threshold is not None:
        cmd += ["--threshold", f"{req.threshold:g}"]
    if req.min_silence_duration is not None:
        cmd += ["--min-silence-duration", f"{req.min_silence_duration:g}"]
    cmd += [str(path) for path in clips]

    pub = _load_publish_cfg(profile)
    job = LabJob(
        job_id=str(uuid.uuid4()),
        source=str(clips[0]),
        profile=profile,
        language=str(pub.get("language", "fr")),
        model=str(pub.get("model", "medium")),
        kind="audio",
        sources=[str(path) for path in clips],
        output=str(out),
        do_remove_silence=req.do_remove_silence,
        silence_threshold=req.threshold,
        silence_min_duration=req.min_silence_duration,
        steps=[LabStep("Extract audio (merge → silence → OGG)")],
        operations=["extract_audio"],
    )
    job.files["audio"] = str(out)
    _jobs[job.job_id] = job
    asyncio.create_task(
        _run_command_job(job, cmd, out, timeout=_SPAWN_TIMEOUT_S)
    )
    return {"job_id": job.job_id, "output": str(out)}


# ── API: advertisement builder (TTS + slideshow) ─────────────────────────────


class AdDraftRequest(BaseModel):
    profile: str = ""
    draft: dict[str, Any] = {}


class AdRequest(BaseModel):
    text: str
    engine: str = ""
    voice: str = ""
    language: str = ""
    speed: float | None = None
    accelerate: float | None = None
    images: list[str]
    durations: list[float] | None = None
    aspect: str = "16:9"
    fit: str = "resize"
    fps: int = 30
    overlay_title: str = ""
    overlay_subtitle: str = ""
    overlay_position: str = ""
    overlay_font: str = ""
    overlay_size: str = ""
    overlay_fg: str = ""
    overlay_bg: str = ""
    overlay_effect: str = ""
    overlay_style: str = ""
    overlay_band_size: int | None = None
    overlay_size_pct: float | None = None
    overlay_offset: int | None = None  # legacy: applies to both offsets when set
    overlay_offset_text: int | None = None
    overlay_offset_band: int | None = None
    output: str = ""
    profile: str = ""


def _ad_request_draft(req: AdRequest) -> dict[str, Any]:
    return {
        "text": req.text,
        "engine": req.engine,
        "voice": req.voice,
        "language": req.language,
        "speed": req.speed,
        "accelerate": req.accelerate,
        "images": list(req.images),
        "durations": list(req.durations) if req.durations is not None else [],
        "aspect": req.aspect,
        "fit": req.fit,
        "fps": req.fps,
        "overlay_title": req.overlay_title,
        "overlay_subtitle": req.overlay_subtitle,
        "overlay": {
            "position": req.overlay_position,
            "font": req.overlay_font,
            "size": req.overlay_size,
            "fg": req.overlay_fg,
            "bg": req.overlay_bg,
            "effect": req.overlay_effect,
            "style": req.overlay_style,
            "band_size": req.overlay_band_size,
            "size_pct": req.overlay_size_pct,
            "offset_text": req.overlay_offset_text,
            "offset_band": req.overlay_offset_band,
            "offset": req.overlay_offset,
        },
        "output": req.output,
    }


@router.get("/ad/state")
async def ad_state(profile: str | None = Query(default=None)):
    if not profile:
        profile = resolve_profile()
    engines = await _sound_engines()
    draft = _load_ad_draft(profile)
    last_output = str(draft.get("last_output") or "")
    last_voice = str(draft.get("last_voice") or "")
    return {
        "profile": profile,
        "draft": draft,
        "last_output_exists": bool(last_output) and Path(last_output).expanduser().is_file(),
        "last_voice_exists": bool(last_voice) and Path(last_voice).expanduser().is_file(),
        "overlay_defaults": _ad_overlay_defaults(profile),
        "tts": {
            "engines": engines,
            "default_engine": _sound_default_engine(profile),
        },
        "ad_images_path": _ad_images_path(),
        "ad_images_root": str(_ad_images_root()),
    }


@router.post("/ad/draft")
async def save_ad_draft(req: AdDraftRequest):
    profile = (req.profile or resolve_profile()).strip()
    if not profile or "/" in profile or "\\" in profile or ".." in profile:
        raise HTTPException(status_code=400, detail=f"Invalid profile {profile!r}")
    if not isinstance(req.draft, dict):
        raise HTTPException(status_code=400, detail="draft must be an object")
    draft = _write_ad_draft(profile, req.draft)
    return {"ok": True, "draft": draft}


@router.get("/list-ad-images")
async def list_ad_images(profile: str | None = Query(default=None)):
    del profile
    root = _ad_images_root()
    if not root.is_dir():
        return {"files": [], "source_path": str(root), "error": f"Image folder not found: {root}"}
    entries = []
    for file in root.iterdir():
        if not file.is_file() or file.suffix.lower() not in _IMAGE_EXTENSIONS:
            continue
        try:
            file.resolve().relative_to(root)
        except (OSError, ValueError):
            continue  # symlink escaping the image folder
        entries.append(file)
    entries.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return {
        "files": [
            {"name": f.name, "path": str(f), "mtime": f.stat().st_mtime}
            for f in entries
        ],
        "source_path": str(root),
    }


def _ad_overlay_values(req: AdRequest, profile: str) -> dict[str, Any]:
    defaults = _ad_overlay_defaults(profile)

    def chosen(value, key: str, *, allow_none: bool = False):
        if value in (None, ""):
            return defaults[key]
        return value

    position = str(chosen(req.overlay_position, "position"))
    if position not in _AD_OVERLAY_POSITIONS:
        raise HTTPException(status_code=400, detail=f"Invalid overlay position {position!r}")
    effect = str(chosen(req.overlay_effect, "effect"))
    if effect not in _AD_OVERLAY_EFFECTS:
        raise HTTPException(status_code=400, detail=f"Invalid overlay effect {effect!r}")
    style = str(chosen(req.overlay_style, "style"))
    if style not in _AD_OVERLAY_STYLES:
        raise HTTPException(status_code=400, detail=f"Invalid overlay style {style!r}")
    band_size = req.overlay_band_size if req.overlay_band_size is not None else defaults["band_size"]
    size_pct = req.overlay_size_pct if req.overlay_size_pct is not None else defaults["size_pct"]
    legacy_offset = req.overlay_offset
    offset_text = (
        req.overlay_offset_text if req.overlay_offset_text is not None
        else (legacy_offset if legacy_offset is not None else defaults["offset_text"])
    )
    offset_band = (
        req.overlay_offset_band if req.overlay_offset_band is not None
        else (legacy_offset if legacy_offset is not None else defaults["offset_band"])
    )
    if not (0 <= int(band_size) <= 100):
        raise HTTPException(status_code=400, detail="band_size must be between 0 and 100")
    if not (1 <= float(size_pct) <= 1000):
        raise HTTPException(status_code=400, detail="size_pct must be between 1 and 1000")
    if not (-100 <= int(offset_text) <= 100):
        raise HTTPException(status_code=400, detail="text offset must be between -100 and 100")
    if not (-100 <= int(offset_band) <= 100):
        raise HTTPException(status_code=400, detail="band offset must be between -100 and 100")
    return {
        "position": position,
        "font": str(chosen(req.overlay_font, "font")),
        "size": str(chosen(req.overlay_size, "size")),
        "fg": str(chosen(req.overlay_fg, "fg")),
        "bg": str(chosen(req.overlay_bg, "bg")),
        "effect": effect,
        "style": style,
        "band_size": int(band_size),
        "size_pct": float(size_pct),
        "offset_text": int(offset_text),
        "offset_band": int(offset_band),
    }


async def _run_ad_job(
    job: LabJob,
    *,
    profile: str,
    out_path: Path,
    voice_path: Path,
    text_path: Path,
    need_tts: bool,
    tts_cmd: list[str],
    slideshow_cmd: list[str],
) -> None:
    tts_step = job.steps[0]
    slide_step = job.steps[1]
    try:
        if need_tts:
            rc = await _run_step(job, tts_step, tts_cmd, timeout=_SPAWN_TIMEOUT_S)
            await _finish_step(tts_step, rc, [voice_path])
            if voice_path.stat().st_size <= 0:
                raise RuntimeError("TTS produced an empty audio file")
        else:
            now = time.time()
            tts_step.status = "skipped"
            tts_step.start_time = tts_step.end_time = now
            tts_step.output = f"Reusing cached voice ({voice_path.name})"

        rc = await _run_step(job, slide_step, slideshow_cmd, timeout=_SPAWN_TIMEOUT_S)
        await _finish_step(slide_step, rc, [out_path])
        job.status = "done"
    except Exception as exc:  # noqa: BLE001 - surfaced in the UI
        job.status = "error"
        job.error = f"{type(exc).__name__}: {exc}"
        for step in (tts_step, slide_step):
            if step.status == "running":
                step.status = "error"
                step.end_time = time.time()
                step.output = (step.output + f"\n[error] {job.error}").strip()
    finally:
        job.end_time = time.time()
        try:
            if out_path.exists():
                job.duration_seconds = await _get_video_duration_cli(str(out_path))
        except Exception:
            pass
        try:
            if job.status == "done":
                _write_ad_draft(profile, {
                    "last_output": str(out_path),
                    "last_voice": str(voice_path),
                    "last_error": "",
                })
            else:
                _write_ad_draft(profile, {
                    "last_voice": str(voice_path) if voice_path.exists() else "",
                    "last_error": job.error,
                })
        except Exception:
            pass


@router.post("/advertisement")
async def advertisement(req: AdRequest):
    profile = (req.profile or resolve_profile()).strip()
    if not profile:
        profile = resolve_profile()

    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Enter the voice-over text to synthesize")
    if not req.images:
        raise HTTPException(status_code=400, detail="Select at least one image")

    aspect = (req.aspect or "16:9").strip()
    if aspect not in _AD_ASPECTS:
        raise HTTPException(status_code=400, detail=f"Invalid aspect {aspect!r}; expected 16:9 or 9:16")
    fit = (req.fit or "resize").strip()
    if fit not in _AD_FIT_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid fit mode {fit!r}; expected resize, crop or pad")
    if not (1 <= int(req.fps) <= 120):
        raise HTTPException(status_code=400, detail="fps must be between 1 and 120")
    if req.speed is not None and req.speed <= 0:
        raise HTTPException(status_code=400, detail="speed must be greater than 0")
    if req.accelerate is not None and not (0.25 <= req.accelerate <= 4.0):
        raise HTTPException(status_code=400, detail="accelerate must be between 0.25 and 4.0")
    if (req.overlay_subtitle or "").strip() and not (req.overlay_title or "").strip():
        raise HTTPException(status_code=400, detail="Overlay subtitle requires an overlay title")

    images = [_validate_ad_image(raw) for raw in req.images]
    if req.durations is not None:
        if len(req.durations) != len(images):
            raise HTTPException(
                status_code=400,
                detail=f"Expected {len(images)} durations (one per image), got {len(req.durations)}",
            )
        if any(not math.isfinite(float(d)) or float(d) <= 0 for d in req.durations):
            raise HTTPException(status_code=400, detail="Every image duration must be greater than 0 seconds")
    overlay = _ad_overlay_values(req, profile)

    if _is_busy():
        raise HTTPException(status_code=409, detail="A Video Lab job is already running")

    root = _source_root(profile)
    out = _resolve_output(root, req.output, "ad", ".mp4")
    voice_key = _ad_tts_key(profile, req)
    ad_dir = _ad_dir(profile)
    ad_dir.mkdir(parents=True, exist_ok=True)
    voice_path = ad_dir / f"voice_{voice_key[:16]}.wav"
    text_path = ad_dir / f"voice_{voice_key[:16]}.txt"
    need_tts = not (voice_path.is_file() and voice_path.stat().st_size > 0)

    _write_ad_draft(profile, _ad_request_draft(req))

    engine = (req.engine or "").strip()
    tts_cmd = [_sound(), "speak", "--file", str(text_path), "--output", str(voice_path), "--format", "json"]
    if engine:
        tts_cmd += ["--engine", engine]
    if (req.voice or "").strip():
        tts_cmd += ["--voice", req.voice.strip()]
    if (req.language or "").strip():
        tts_cmd += ["--language", req.language.strip()]
    if req.speed is not None:
        tts_cmd += ["--speed", f"{req.speed:g}"]
    if req.accelerate is not None:
        tts_cmd += ["--accelerate", f"{req.accelerate:g}"]
    if need_tts:
        text_path.write_text(text, encoding="utf-8")

    title = (req.overlay_title or "").strip()
    subtitle = (req.overlay_subtitle or "").strip()
    slideshow_cmd = [
        _video(), "slideshow",
        *[str(p) for p in images],
        "--audio", str(voice_path),
        "--aspect", aspect,
        "--fit", fit,
        "--fps", str(int(req.fps)),
        "--output", str(out),
        "--format", "json",
    ]
    if req.durations is not None:
        slideshow_cmd += ["--durations", ",".join(f"{float(d):g}" for d in req.durations)]
    if title:
        slideshow_cmd += [
            "--overlay-title", title,
            "--overlay-position", overlay["position"],
            "--overlay-font", overlay["font"],
            "--overlay-size", overlay["size"],
            "--overlay-fg", overlay["fg"],
            "--overlay-bg", overlay["bg"],
            "--overlay-effect", overlay["effect"],
            "--overlay-style", overlay["style"],
            "--overlay-band-size", str(overlay["band_size"]),
            "--overlay-size-pct", f"{overlay['size_pct']:g}",
            "--overlay-offset-text", str(overlay["offset_text"]),
            "--overlay-offset-band", str(overlay["offset_band"]),
        ]
        if subtitle:
            slideshow_cmd += ["--overlay-subtitle", subtitle]

    pub = _load_publish_cfg(profile)
    job = LabJob(
        job_id=str(uuid.uuid4()),
        source=str(images[0]),
        profile=profile,
        language=str(pub.get("language", "fr")),
        model=str(pub.get("model", "medium")),
        kind="advertisement",
        sources=[str(p) for p in images],
        output=str(out),
        steps=[
            LabStep("Generate voice (TTS)" if need_tts else "Voice (cached)"),
            LabStep(f"Build slideshow ({len(images)} image(s), {aspect}, {fit})"),
        ],
        operations=["advertisement"],
    )
    job.files["ad"] = str(out)
    job.files["ad_voice"] = str(voice_path)
    _jobs[job.job_id] = job
    asyncio.create_task(
        _run_ad_job(
            job,
            profile=profile,
            out_path=out,
            voice_path=voice_path,
            text_path=text_path,
            need_tts=need_tts,
            tts_cmd=tts_cmd,
            slideshow_cmd=slideshow_cmd,
        )
    )
    return {"job_id": job.job_id, "output": str(out), "voice_cached": not need_tts}
