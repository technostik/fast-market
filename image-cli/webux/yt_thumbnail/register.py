from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from common import structlog
from common.core.config import load_tool_config
from common.webux.base import WebuxPluginManifest
from common.webux.transcripts import find_transcript

logger = structlog.get_logger(__name__)

router = APIRouter()

#: Same source dir / extensions as long_publish, so both tabs see the same
#: videos and share the per-video ``*-long-meta.json`` thumbnail keys.
DEFAULT_VIDEO_SOURCE_PATH = "/home/joriel/Vidéos"
DEFAULT_VIDEO_EXTENSIONS = "mp4,mkv,webm"

#: Engines with true img2img (init_image) support for the "small changes"
#: edit loop. Cloud engines have no img2img — the current image is sent
#: back as a reference image instead.
IMG2IMG_ENGINES = frozenset({"flux2", "qwen21", "qwen21turbo"})

#: Uploaded/accepted source-image extensions for multi-image compose.
SOURCE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}

#: Workspace used when no video is selected. Generation, edit, overlay and
#: uploads write ``<DRAFT_STEM>_thumb_*`` / ``_src_*`` in the video source
#: dir. Push is the only action that needs a real video.
DRAFT_STEM = "thumbnail_draft"

_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _image() -> str:
    return shutil.which("image") or "image"


def _yt() -> str:
    return shutil.which("youtube") or "youtube"


def _prompt() -> str:
    return shutil.which("prompt") or "prompt"


def _video() -> str:
    return shutil.which("video") or "video"


def _job_env(profile: str | None = None) -> dict:
    """Environment for subprocesses: the meta's publish profile wins.

    The prompt store and the YouTube credentials are per profile, so scene /
    title suggestions must run under the profile the video was published with,
    not whatever profile the webux process happens to serve.
    """
    env = os.environ.copy()
    if profile:
        env["FASTMARKET_PROFILE"] = profile
    return env


@contextlib.contextmanager
def _profile_context(profile: str | None):
    """Temporarily point ``load_tool_config`` at another profile."""
    if not profile:
        yield
        return
    old = os.environ.get("FASTMARKET_PROFILE")
    os.environ["FASTMARKET_PROFILE"] = profile
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("FASTMARKET_PROFILE", None)
        else:
            os.environ["FASTMARKET_PROFILE"] = old


def _publish_cfg(profile: str | None = None) -> dict:
    """Read ``youtube.publish`` (video source dir shared with long_publish)."""
    try:
        with _profile_context(profile):
            cfg = load_tool_config("youtube")
        pub = cfg.get("youtube", {}).get("publish", {})
        return pub if isinstance(pub, dict) else {}
    except Exception:
        return {}


def _image_overlay_defaults() -> dict:
    """Defaults from the image CLI ``overlay:`` config group."""
    try:
        cfg = load_tool_config("image")
        ov = cfg.get("overlay", {}) if isinstance(cfg, dict) else {}
        return ov if isinstance(ov, dict) else {}
    except Exception:
        return {}


def _overlay_defaults() -> dict:
    """Config-panel overlay, then the image CLI overlay group.

    The long-publish config panel (``thumbnail_overlay_*``) is the thumbnail
    style. It wins over the image CLI group. Empty panel fields fall through.
    """
    pub = _publish_cfg()
    img = _image_overlay_defaults()

    def pick(pub_key: str, img_key: str, default=""):
        value = pub.get(pub_key)
        if value in (None, "", 0):
            value = img.get(img_key, default)
        return value if value not in (None, "") else default

    def _as_int(value) -> int | None:
        if value in (None, ""):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def offset_default(pub_key: str, legacy_pub_key: str, img_key: str, legacy_img_key: str) -> int:
        # Dedicated keys win, including an explicit 0. Legacy single offsets
        # (non-zero only, matching the old "0 = unset" rule) split to both.
        if pub_key in pub:
            value = _as_int(pub.get(pub_key))
            if value is not None:
                return value
        legacy = _as_int(pub.get(legacy_pub_key))
        if legacy:
            return legacy
        if img_key in img:
            value = _as_int(img.get(img_key))
            if value is not None:
                return value
        legacy = _as_int(img.get(legacy_img_key))
        if legacy:
            return legacy
        return 0

    return {
        "fg": str(pick("thumbnail_overlay_fg", "fg") or ""),
        "bg": str(pick("thumbnail_overlay_bg", "bg") or ""),
        "effect": str(pick("thumbnail_overlay_effect", "effect") or ""),
        "style": str(img.get("style") or ""),
        "band_size": int(pick("thumbnail_overlay_band_size", "band_size", 0) or 0),
        "size_pct": float(pick("thumbnail_overlay_size_pct", "size_pct", 0) or 0),
        "offset_text": offset_default(
            "thumbnail_overlay_offset_text", "thumbnail_overlay_offset",
            "offset_text_pct", "offset_pct",
        ),
        "offset_band": offset_default(
            "thumbnail_overlay_offset_band", "thumbnail_overlay_offset",
            "offset_band_pct", "offset_pct",
        ),
        "position": (
            f"{img.get('vpos', 'bottom')}-{img.get('hpos', 'center')}"
            if img.get("vpos") or img.get("hpos")
            else ""
        ),
    }


def _fill_overlay(ov: OverlayOptions) -> OverlayOptions:
    """Blank request fields take the config-panel / image overlay defaults."""
    defaults = _overlay_defaults()
    offset_text = (
        ov.offset_text if ov.offset_text is not None
        else (ov.offset if ov.offset is not None else defaults["offset_text"])
    )
    offset_band = (
        ov.offset_band if ov.offset_band is not None
        else (ov.offset if ov.offset is not None else defaults["offset_band"])
    )
    return OverlayOptions(
        fg=(ov.fg or "").strip() or defaults["fg"],
        bg=(ov.bg or "").strip() or defaults["bg"],
        effect=(ov.effect or "").strip() or defaults["effect"],
        style=(ov.style or "").strip() or defaults["style"],
        band_size=ov.band_size or defaults["band_size"],
        size_pct=ov.size_pct or defaults["size_pct"],
        offset_text=offset_text,
        offset_band=offset_band,
        position=(ov.position or "").strip() or defaults["position"],
    )


def _source_dir() -> Path:
    pub = _publish_cfg()
    d = Path(pub.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH)).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d.resolve()


def _extension_set(extensions: str) -> set[str]:
    return {"." + e.strip().lstrip(".").lower() for e in extensions.split(",") if e.strip()}


def _assert_inside(path: Path, root: Path) -> Path:
    """Containment guard: resolved path must live under root (HTTP 403)."""
    resolved = path.expanduser().resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=403, detail=f"Path escapes {root}: {path}")
    return resolved


def _meta_path(source: Path) -> Path:
    return source.parent / f"{source.stem}-long-meta.json"


def _find_meta_path(source: Path) -> Path:
    """Locate the meta sidecar that describes ``source``.

    The publish pipeline writes the meta next to the *input* video (named
    after the run timestamp) and then renames the processed output to its
    final title. A published video therefore has no meta named after it;
    find the sidecar whose ``files`` entry points at it (``final_video``).
    """
    direct = _meta_path(source)
    if direct.exists():
        return direct
    try:
        wanted = source.expanduser().resolve()
    except OSError:
        return direct
    for candidate in sorted(source.parent.glob("*-long-meta.json")):
        if candidate == direct:
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, dict):
            continue
        for value in files.values():
            if not isinstance(value, str) or not value:
                continue
            try:
                if Path(value).expanduser().resolve() == wanted:
                    return candidate
            except OSError:
                continue
    return direct


def _thumb_anchor(source: Path) -> tuple[Path, str]:
    """Directory + stem holding a video's ``<stem>_thumb_*`` files.

    Long Publish renames the processed video to its title at step 2 and keeps
    the sidecar (and the thumbnails) under the *original input* stem. A
    published video therefore has no thumbnails named after it; resolve the
    series through the meta ``source`` instead.
    """
    meta_path = _find_meta_path(source)
    if meta_path != _meta_path(source):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        src = data.get("source") if isinstance(data, dict) else None
        if isinstance(src, str) and src.strip():
            anchor = Path(src).expanduser()
            if anchor.parent.is_dir():
                return anchor.parent, anchor.stem
    return source.parent, source.stem


def _load_meta(source: Path) -> dict:
    p = _find_meta_path(source)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    return {}


def _save_meta(source: Path, meta: dict) -> None:
    _find_meta_path(source).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _parse_generate_output(text: str) -> tuple[str, str]:
    """Parse the JSON block from ``image generate`` / ``image overlay``."""
    start = text.find("{")
    end = text.rfind("}") + 1
    if start == -1 or end <= start:
        return "", ""
    try:
        data = json.loads(text[start:end])
    except (json.JSONDecodeError, ValueError, TypeError):
        return "", ""
    return data.get("path", "") or "", data.get("base_path", "") or ""


def _next_version(out_dir: Path, stem: str) -> int:
    versions = []
    for f in out_dir.glob(f"{stem}_thumb_*.*"):
        idx = f.stem.rfind("_thumb_")
        if idx != -1 and f.stem[idx + 7 :].isdigit():
            versions.append(int(f.stem[idx + 7 :]))
    return max(versions, default=0) + 1


def _place_thumb(
    out_dir: Path, stem: str, overlay_path: str, base_path: str, version: int
) -> tuple[str, str]:
    """Rename CLI outputs to ``<stem>_thumb[_overlay]_<N>.<ext>`` in place."""
    new_overlay, new_base = overlay_path, base_path
    if overlay_path and Path(overlay_path).expanduser().exists():
        p = Path(overlay_path).expanduser()
        target = out_dir / f"{stem}_thumb_overlay_{version}{p.suffix}"
        if p.resolve() != target.resolve():
            p.replace(target)
        new_overlay = str(target.resolve())
    if base_path and Path(base_path).expanduser().exists():
        b = Path(base_path).expanduser()
        target = out_dir / f"{stem}_thumb_{version}{b.suffix}"
        if b.resolve() != target.resolve():
            b.replace(target)
        new_base = str(target.resolve())
    return new_overlay, new_base


def _overlay_opts(
    cmd: list[str],
    fg: str = "",
    bg: str = "",
    effect: str = "",
    style: str = "",
    band_size: int = 0,
    size_pct: float = 0,
    offset_text: int | None = None,
    offset_band: int | None = None,
    position: str = "",
    offset: int | None = None,
) -> list[str]:
    """Append explicit overlay flags (None = image CLI default)."""
    if fg:
        cmd += ["--overlay-fg", fg]
    if bg:
        cmd += ["--overlay-bg", bg]
    if effect:
        cmd += ["--overlay-effect", effect]
    if style:
        cmd += ["--overlay-style", style]
    if band_size:
        cmd += ["--overlay-band-size", str(band_size)]
    if size_pct:
        cmd += ["--overlay-size-pct", str(size_pct)]
    if offset is not None:
        cmd += ["--overlay-offset", str(offset)]
    if offset_text is not None:
        cmd += ["--overlay-offset-text", str(offset_text)]
    if offset_band is not None:
        cmd += ["--overlay-offset-band", str(offset_band)]
    if position:
        cmd += ["--position", position]
    return cmd


def _resolve_video(source_raw: str, root: Path) -> Path:
    """Resolve + validate a video source inside the source dir."""
    if not (source_raw or "").strip():
        raise HTTPException(status_code=400, detail="Select a video first")
    source = _assert_inside(Path(source_raw.strip()), root)
    if not source.exists() or not source.is_file():
        raise HTTPException(status_code=400, detail=f"File not found: {source}")
    return source


def _work_source(source_raw: str, root: Path) -> Path:
    """Video file when one is selected, otherwise the draft anchor.

    The draft anchor is not a file. Its stem names thumbnails and the
    sidecar meta written next to the videos.
    """
    if not (source_raw or "").strip():
        return root / DRAFT_STEM
    return _resolve_video(source_raw, root)


def _resolve_image_param(value: str, root: Path) -> Path:
    """Resolve an image path parameter with containment + existence checks."""
    p = _assert_inside(Path(value), root)
    if not p.exists():
        raise HTTPException(status_code=400, detail=f"Image not found: {value}")
    return p


class OverlayOptions(BaseModel):
    fg: str = ""
    bg: str = ""
    effect: str = ""
    style: str = ""
    band_size: int = 0
    size_pct: float = 0
    offset: int | None = None  # legacy: applies to both offsets when set
    offset_text: int | None = None
    offset_band: int | None = None
    position: str = ""


class ComposeRequest(BaseModel):
    source: str = ""
    prompt: str = ""
    engine: str = ""
    sources: list[str] = []  # up to 4 reference images (absolute paths)
    seed: int | None = None
    steps: int | None = None
    guidance: float | None = None
    title: str = ""  # overlay text applied at generation time
    subtitle: str = ""  # second line; empty means none on this compose
    overlay: OverlayOptions = OverlayOptions()


class EditRequest(BaseModel):
    source: str = ""
    prompt: str = ""  # the small change, e.g. "warmer background, keep the face"
    base: str = ""  # empty = current thumbnail (else explicit image path)
    engine: str = ""
    strength: float = 0.5  # img2img strength (local engines only)
    seed: int | None = None
    steps: int | None = None
    guidance: float | None = None
    title: str = ""  # re-applied overlay after the edit (empty = keep stored)
    subtitle: str = ""  # empty = keep the stored subtitle
    overlay: OverlayOptions = OverlayOptions()


class OverlayRequest(BaseModel):
    source: str = ""
    base: str = ""  # empty = current thumbnail_base (else explicit image path)
    title: str = ""
    subtitle: str = ""  # empty clears the subtitle on this apply
    overlay: OverlayOptions = OverlayOptions()


class PushRequest(BaseModel):
    source: str = ""
    thumbnail: str = ""


class AdoptRequest(BaseModel):
    source: str = ""
    # Existing image inside the source dir (a history version, usually).
    path: str = ""


# ── Config / engines / videos ─────────────────────────────────────────────

@router.get("/config")
async def get_config():
    pub = _publish_cfg()
    return {
        "video_source_path": pub.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH),
        "video_extensions": pub.get("video_extensions", DEFAULT_VIDEO_EXTENSIONS),
        "thumbnail_engine": pub.get("thumbnail_engine", ""),
        "overlay_defaults": _overlay_defaults(),
    }


@router.get("/list-engines")
async def list_engines():
    try:
        proc = await asyncio.create_subprocess_exec(
            _image(), "setup", "engine", "list", "-f", "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode:
            return {"engines": [], "default": ""}
        data = json.loads(stdout.decode(errors="replace"))
        return {
            "engines": data.get("engines", []),
            "default": data.get("default", ""),
        }
    except Exception:
        return {"engines": [], "default": ""}


@router.get("/list-videos")
async def list_videos(
    path: str = Query(default=""),
    extensions: str = Query(default=""),
):
    pub = _publish_cfg()
    root = Path(
        path or pub.get("video_source_path", DEFAULT_VIDEO_SOURCE_PATH)
    ).expanduser()
    if not root.exists() or not root.is_dir():
        return {"videos": [], "error": f"Directory not found: {root}"}
    exts = _extension_set(extensions or pub.get("video_extensions", DEFAULT_VIDEO_EXTENSIONS))
    files = sorted(
        (f for f in root.iterdir() if f.is_file() and f.suffix.lower() in exts),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    visible = []
    for f in files:
        meta = _load_meta(f)
        thumb = meta.get("files", {}).get("thumbnail", "") if isinstance(meta.get("files"), dict) else ""
        base = meta.get("files", {}).get("thumbnail_base", "") if isinstance(meta.get("files"), dict) else ""
        visible.append({
            "name": f.name,
            "path": str(f.resolve()),
            "mtime": f.stat().st_mtime,
            "thumbnail": thumb,
            "thumbnail_base": base,
            "video_url": meta.get("video_url", ""),
            "overlay_title": meta.get("thumbnail_overlay_title", ""),
            "overlay_subtitle": meta.get("thumbnail_overlay_subtitle", ""),
            "prompt": meta.get("thumbnail_prompt", ""),
            "has_thumbnail": bool(thumb and Path(thumb).expanduser().exists()),
        })
    return {"videos": visible}


@router.get("/history")
async def history(source: str = Query(default="")):
    root = _source_dir()
    src = _work_source(source, root)
    out_dir, stem = _thumb_anchor(src)
    thumbs = sorted(
        (f for f in out_dir.glob(f"{stem}_thumb_*.*") if f.is_file()),
        key=lambda f: f.stat().st_mtime,
    )
    meta = _load_meta(src)
    files = meta.get("files", {}) or {}
    found = find_transcript(src, files, meta.get("transcript_text", "")) if src.exists() else None
    video_url = meta.get("video_url", "") or ""
    return {
        "source": str(src),
        "current": files.get("thumbnail", ""),
        "base": files.get("thumbnail_base", ""),
        "overlay_title": meta.get("thumbnail_overlay_title", ""),
        "overlay_subtitle": meta.get("thumbnail_overlay_subtitle", ""),
        # Suggestion produced by long_publish step 3 (or by this tab).
        "scene_suggestion": meta.get("thumbnail_prompt", ""),
        "has_transcript": found is not None,
        "transcript_path": str(found.path) if found else "",
        "published": bool(video_url),
        "video_url": video_url,
        "versions": [
            {"path": str(f.resolve()), "name": f.name, "mtime": f.stat().st_mtime}
            for f in thumbs
        ],
    }


@router.get("/download")
async def download_file(file: str = Query(...)):
    root = _source_dir()
    p = _resolve_image_param(file, root)
    suffix = p.suffix.lower()
    mime = _IMAGE_MIME.get(suffix, "application/octet-stream")
    if suffix in {".mp4", ".mkv", ".webm", ".mov"}:
        mime = "video/mp4"
    return FileResponse(str(p), media_type=mime, filename=p.name)


# ── Compose / edit / overlay (background jobs with live logs) ─────────────
#
# ``image generate`` can run for 10+ minutes (weight download, denoising),
# so compose/edit/overlay spawn a background asyncio task and return a
# ``job_id`` immediately. The task streams the subprocess stderr into the
# job log line-by-line; the frontend polls ``GET /job/{id}`` and renders a
# live console. Fast validation failures (400s) still raise synchronously.

_jobs: dict[str, dict] = {}

_JOB_LOG_MAX_LINES = 500
_JOB_LOG_MAX_LINE = 400
_MAX_JOBS = 20


def _new_job(action: str, source: str) -> str:
    job_id = uuid.uuid4().hex[:8]
    _jobs[job_id] = {
        "job_id": job_id,
        "action": action,
        "source": source,
        "status": "running",  # running | done | error
        "log": [],
        "result": None,
        "error": "",
        "done": asyncio.Event(),
    }
    # Prune oldest finished jobs so the dict stays small.
    finished = [j for j in _jobs.values() if j["status"] != "running"]
    for old in sorted(finished, key=lambda j: j["job_id"])[: max(0, len(finished) - _MAX_JOBS)]:
        _jobs.pop(old["job_id"], None)
    return job_id


def _job_log(job_id: str, line: str) -> None:
    job = _jobs.get(job_id)
    if job is None:
        return
    line = line.rstrip()
    if len(line) > _JOB_LOG_MAX_LINE:
        line = line[:_JOB_LOG_MAX_LINE] + "…"
    job["log"].append(line)
    del job["log"][: -_JOB_LOG_MAX_LINES]


def _finish_job(job_id: str, result: dict | None = None, error: str = "") -> None:
    job = _jobs.get(job_id)
    if job is None:
        return
    if error:
        job["status"] = "error"
        job["error"] = error
        _job_log(job_id, f"FAILED: {error}")
        logger.error("yt_thumbnail_job_failed", job_id=job_id, error=error)
    else:
        job["status"] = "done"
        job["result"] = result or {}
        _job_log(job_id, "Done.")
    job["done"].set()


async def _run_and_log(job_id: str, cmd: list[str], env: dict | None = None) -> str:
    """Spawn ``cmd``, stream its stderr into the job log, return stdout.

    Raises RuntimeError (recorded in the log) when the process fails.
    The full command line is logged with the prompt truncated — prompts
    can be long and secrets must never appear (no secrets are passed).
    """
    shown = [c if len(c) < 80 else c[:77] + "…" for c in cmd]
    _job_log(job_id, "$ " + " ".join(shown))
    started = asyncio.get_running_loop().time()
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=env,
    )

    async def _drain() -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            _job_log(job_id, line.decode(errors="replace"))

    await asyncio.gather(proc.wait(), _drain())
    stdout = (await proc.stdout.read()).decode(errors="replace")
    elapsed = asyncio.get_running_loop().time() - started
    _job_log(job_id, f"(process exited code={proc.returncode} in {elapsed:.1f}s)")
    if proc.returncode:
        tail = "\n".join(_jobs[job_id]["log"][-5:]).strip()
        raise RuntimeError(tail or f"Exit code {proc.returncode}")
    return stdout


@router.get("/job/{job_id}")
async def job_status(job_id: str):
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "job_id": job["job_id"],
        "action": job["action"],
        "source": job["source"],
        "status": job["status"],
        "log": "\n".join(job["log"]),
        "result": job["result"],
        "error": job["error"],
    }


# ── Scene / overlay suggestions (same prompts as long_publish step 3) ─────
#
# Suggestions can need a Whisper pass (10+ minutes on a long video), so they
# follow the same job pattern as compose/edit/overlay.


class SuggestRequest(BaseModel):
    source: str = ""
    #: Free text written in the Compose box. Used as a guideline on top of
    #: the transcript (empty = transcript only, the historical behaviour).
    guideline: str = ""


#: Huge pastes would blow the LLM context; a brief is a few lines anyway.
_GUIDELINE_MAX_CHARS = 4000

#: Framing used when the prompt template has no ``{guideline}`` placeholder
#: (custom / older prompts): the guideline is merged into the transcript
#: input, so it is still read as an instruction rather than as transcript.
_GUIDELINE_NOTE = (
    "[Direction de l'auteur — prioritaire sur la conceptualisation : elle fixe le "
    "sujet, le cadrage ou la métaphore à montrer, et doit être reliée à la tension "
    "du texte ci-dessous.]"
)


def _suggestion_prompt_names(profile: str | None) -> tuple[str, str]:
    pub = _publish_cfg(profile)
    scene = str(pub.get("default_thumbnail_prompt") or "").strip() or "youtube-thumbnail"
    title = (
        str(pub.get("default_thumbnail_overlay_prompt") or "").strip()
        or "youtube-thumbnail-title"
    )
    return scene, title


def _record_transcript(source: Path, meta: dict, path: Path) -> None:
    """Remember where the reused transcript lives (never overwrite an entry)."""
    files = dict(meta.get("files") or {})
    if files.get("transcript_txt"):
        return
    files["transcript_txt"] = str(path)
    meta["files"] = files
    _save_meta(source, meta)


async def _ensure_transcript(
    job_id: str, source: Path, meta: dict, profile: str | None
) -> Path:
    """Reuse a transcript already on disk, or transcribe ``source`` now."""
    files = dict(meta.get("files") or {})
    found = find_transcript(source, files, meta.get("transcript_text", ""))
    if found is not None:
        _job_log(job_id, f"♻ Reusing transcript ({found.origin}): {found.path}")
        _record_transcript(source, meta, found.path)
        return found.path

    pub = _publish_cfg(profile)
    mode = str(pub.get("transcript_mode", "normal") or "normal")
    if mode == "none":
        raise RuntimeError(
            "Transcript mode is disabled in the publish config; enable it or add "
            f"{source.stem}_transcript.txt next to the video"
        )
    txt = source.parent / f"{source.stem}_transcript.txt"
    cmd = [
        _video(), "extract-transcript", str(source),
        "-o", str(txt), "--format", "txt",
        "-l", str(pub.get("transcript_language", "fr") or "fr"),
        "-m", str(pub.get("transcript_model", "medium") or "medium"),
    ]
    if mode == "groq":
        cmd.append("--use-groq")
    _job_log(job_id, "No transcript found — transcribing now (this can take a while)…")
    await _run_and_log(job_id, cmd, env=_job_env(profile))
    if not txt.exists():
        raise RuntimeError("Transcription finished but no transcript file was written")
    _record_transcript(source, meta, txt)
    return txt


def _temp_input(text: str) -> Path:
    """Write ``text`` to a temp file ``prompt apply`` can read as ``@path``."""
    fd, name = tempfile.mkstemp(prefix="ytthumb-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return Path(name)


async def _prompt_parameters(
    job_id: str, name: str, profile: str | None
) -> set[str] | None:
    """Placeholders declared by a saved prompt (``None`` when unreadable)."""
    try:
        stdout = await _run_and_log(
            job_id, [_prompt(), "get", name, "--format", "json"], env=_job_env(profile)
        )
        payload = json.loads(stdout)
    except (RuntimeError, ValueError):
        return None
    params = payload.get("parameters")
    if not isinstance(params, list):
        return None
    return {str(param) for param in params}


async def _suggest_worker(
    job_id: str, source: Path, kind: str, guideline: str = ""
) -> None:
    try:
        meta = _load_meta(source)
        profile = str(meta.get("profile") or "").strip() or None
        scene_name, title_name = _suggestion_prompt_names(profile)
        name = scene_name if kind == "scene" else title_name
        transcript = await _ensure_transcript(job_id, source, meta, profile)
        guideline = (guideline or "").strip()
        if len(guideline) > _GUIDELINE_MAX_CHARS:
            guideline = guideline[:_GUIDELINE_MAX_CHARS]
            _job_log(job_id, f"guideline truncated to {_GUIDELINE_MAX_CHARS} chars")
        # ``guideline=`` is always passed: templates without the placeholder
        # ignore the extra argument, templates with it resolve to empty when
        # no brief was typed.
        args = [f"transcript=@{transcript}", "guideline="]
        tmp: Path | None = None
        try:
            if guideline:
                params = await _prompt_parameters(job_id, name, profile)
                if params is not None and "guideline" in params:
                    tmp = _temp_input(guideline)
                    args[1] = f"guideline=@{tmp}"
                    _job_log(job_id, "guideline passed as {guideline}")
                else:
                    tmp = _temp_input(
                        f"{_GUIDELINE_NOTE}\n{guideline}\n\n"
                        f"{transcript.read_text(encoding='utf-8', errors='replace')}"
                    )
                    args[0] = f"transcript=@{tmp}"
                    _job_log(
                        job_id,
                        f"prompt {name!r} has no {{guideline}} placeholder — "
                        "guideline merged into the transcript input",
                    )
            _job_log(job_id, f"prompt apply {name}")
            stdout = await _run_and_log(
                job_id, [_prompt(), "apply", name, *args], env=_job_env(profile)
            )
        finally:
            if tmp is not None:
                with contextlib.suppress(OSError):
                    tmp.unlink()
        text = stdout.strip()
        if not text:
            raise RuntimeError(f"Prompt {name!r} returned no text")
        meta = _load_meta(source)
        key = "thumbnail_prompt" if kind == "scene" else "thumbnail_overlay_title"
        meta[key] = text
        _save_meta(source, meta)
        _finish_job(job_id, {kind: text, "transcript": str(transcript)})
        logger.info("yt_thumbnail_suggest_done", job_id=job_id, kind=kind, source=str(source))
    except Exception as exc:
        _finish_job(job_id, error=str(exc))


def _start_suggestion(req: SuggestRequest, kind: str) -> dict:
    root = _source_dir()
    source = _resolve_video(req.source, root)
    guideline = (req.guideline or "").strip()
    job_id = _new_job(f"suggest-{kind}", str(source))
    asyncio.create_task(_suggest_worker(job_id, source, kind, guideline))
    logger.info(
        "yt_thumbnail_suggest_start", job_id=job_id, kind=kind,
        source=str(source), guideline_chars=len(guideline),
    )
    return {"job_id": job_id}


@router.post("/suggest-scene")
async def suggest_scene(req: SuggestRequest):
    """Suggest an image prompt for the selected video (reuses its transcript)."""
    return _start_suggestion(req, "scene")


@router.post("/suggest-overlay-title")
async def suggest_overlay_title(req: SuggestRequest):
    """Suggest the short overlay text for the selected video."""
    return _start_suggestion(req, "title")


def _update_meta_after(
    source: Path, new_path: str, new_base: str, version: int,
    prompt: str = "", overlay_title: str = "", overlay_subtitle: str | None = None,
) -> dict:
    meta = _load_meta(source)
    files = dict(meta.get("files", {}) or {})
    files["thumbnail"] = new_path
    if new_base:
        files["thumbnail_base"] = new_base
    meta["files"] = files
    meta["thumbnail_version"] = version
    if prompt:
        meta["thumbnail_prompt"] = prompt
    if overlay_title:
        meta["thumbnail_overlay_title"] = overlay_title
    if overlay_subtitle is not None:
        text = overlay_subtitle.strip()
        if text:
            meta["thumbnail_overlay_subtitle"] = text
        else:
            meta.pop("thumbnail_overlay_subtitle", None)
    _save_meta(source, meta)
    return meta


@router.post("/compose")
async def compose(req: ComposeRequest):
    """Start a compose job (returns ``{"job_id"}`` immediately).

    Poll ``GET /job/{id}`` for the live console log and the final
    ``{"thumbnail", "base", "version"}`` result.
    """
    root = _source_dir()
    source = _work_source(req.source, root)
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="A prompt is required to compose")
    refs = []
    for s in (req.sources or [])[:4]:
        p = _resolve_image_param(s, root)
        if p.suffix.lower() not in SOURCE_EXTENSIONS:
            raise HTTPException(status_code=400, detail=f"Not an image: {s}")
        refs.append(str(p))

    job_id = _new_job("compose", str(source))
    asyncio.create_task(_compose_worker(job_id, req, source, refs))
    logger.info(
        "yt_thumbnail_compose_start",
        job_id=job_id, source=str(source),
        engine=req.engine.strip(), refs=len(refs), text_only=not refs,
    )
    return {"job_id": job_id}


async def _compose_worker(
    job_id: str, req: ComposeRequest, source: Path, refs: list[str]
) -> None:
    try:
        prompt = (req.prompt or "").strip()
        out_dir, stem = _thumb_anchor(source)
        version = _next_version(out_dir, stem)
        ov = _fill_overlay(req.overlay)
        cmd = [
            _image(), "generate", prompt,
            "--size", "youtube", "-F", "json", "-v",
            "--output-dir", str(out_dir),
        ]
        for r in refs:
            cmd += ["-R", r]
        if req.engine.strip():
            cmd += ["--engine", req.engine.strip()]
        if req.seed is not None:
            cmd += ["--seed", str(req.seed)]
        if req.steps is not None:
            cmd += ["--steps", str(req.steps)]
        if req.guidance is not None:
            cmd += ["--guidance-scale", str(req.guidance)]
        title = req.title.strip()
        subtitle = req.subtitle.strip()
        if title:
            cmd += ["--title", title]
            if subtitle:
                cmd += ["--subtitle", subtitle]
        cmd = _overlay_opts(
            cmd, ov.fg.strip(), ov.bg.strip(), ov.effect.strip(), ov.style.strip(),
            ov.band_size, ov.size_pct, ov.offset_text, ov.offset_band, ov.position.strip(),
        )
        _job_log(
            job_id,
            f"compose: engine={req.engine.strip() or '(image default)'} "
            f"refs={len(refs)} size=youtube",
        )
        stdout = await _run_and_log(job_id, cmd)
        new_path, new_base = _parse_generate_output(stdout)
        if not new_path or not Path(new_path).expanduser().exists():
            raise RuntimeError("output path not found in command output")
        new_path, new_base = _place_thumb(out_dir, stem, new_path, new_base, version)
        _update_meta_after(
            source, new_path, new_base, version, prompt, title,
            overlay_subtitle=subtitle if title else None,
        )
        _finish_job(
            job_id,
            {"thumbnail": new_path, "base": new_base, "version": version},
        )
    except Exception as exc:
        _finish_job(job_id, error=str(exc))


@router.post("/edit")
async def edit(req: EditRequest):
    """Start a small-change edit job (returns ``{"job_id"}`` immediately).

    Local engines (flux2, qwen21, qwen21turbo) use img2img
    (``--init-image`` + ``--strength``); cloud engines receive the image
    back as a ``-R`` reference since they have no img2img.
    """
    root = _source_dir()
    source = _work_source(req.source, root)
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Describe the small change to apply")
    meta = _load_meta(source)
    files = dict(meta.get("files", {}) or {})

    if req.base.strip():
        base = str(_resolve_image_param(req.base.strip(), root))
    else:
        base = files.get("thumbnail", "") or files.get("thumbnail_base", "")
        if not base or not Path(base).expanduser().exists():
            raise HTTPException(
                status_code=400,
                detail="No current thumbnail to edit; compose one first",
            )
        base = str(Path(base).expanduser().resolve())

    job_id = _new_job("edit", str(source))
    asyncio.create_task(_edit_worker(job_id, req, source, base))
    logger.info(
        "yt_thumbnail_edit_start", job_id=job_id,
        source=str(source), engine=req.engine.strip(),
    )
    return {"job_id": job_id}


async def _edit_worker(
    job_id: str, req: EditRequest, source: Path, base: str
) -> None:
    try:
        prompt = (req.prompt or "").strip()
        engine = req.engine.strip()
        meta = _load_meta(source)
        out_dir, stem = _thumb_anchor(source)
        version = _next_version(out_dir, stem)
        ov = _fill_overlay(req.overlay)
        overlay_title = req.title.strip() or meta.get("thumbnail_overlay_title", "").strip()
        overlay_subtitle = req.subtitle.strip() or str(meta.get("thumbnail_overlay_subtitle") or "").strip()

        cmd = [_image(), "generate", prompt, "--size", "youtube", "-F", "json", "-v",
               "--output-dir", str(out_dir)]
        if engine:
            cmd += ["--engine", engine]
        if req.seed is not None:
            cmd += ["--seed", str(req.seed)]
        if req.steps is not None:
            cmd += ["--steps", str(req.steps)]
        if req.guidance is not None:
            cmd += ["--guidance-scale", str(req.guidance)]
        # img2img when the engine supports it, else reference-image fallback.
        use_img2img = (not engine) or (engine in IMG2IMG_ENGINES)
        if use_img2img:
            cmd += ["--init-image", base, "--strength", str(req.strength)]
        else:
            cmd += ["-R", base]
        if overlay_title:
            cmd += ["--title", overlay_title]
            if overlay_subtitle:
                cmd += ["--subtitle", overlay_subtitle]
        cmd = _overlay_opts(
            cmd, ov.fg.strip(), ov.bg.strip(), ov.effect.strip(), ov.style.strip(),
            ov.band_size, ov.size_pct, ov.offset_text, ov.offset_band, ov.position.strip(),
        )
        _job_log(
            job_id,
            f"edit: engine={engine or '(image default)'} "
            f"mode={'img2img' if use_img2img else 'reference'}",
        )
        stdout = await _run_and_log(job_id, cmd)
        new_path, new_base = _parse_generate_output(stdout)
        if not new_path or not Path(new_path).expanduser().exists():
            raise RuntimeError("output path not found in command output")
        new_path, new_base = _place_thumb(out_dir, stem, new_path, new_base, version)
        _update_meta_after(
            source, new_path, new_base or base, version, prompt, overlay_title,
            overlay_subtitle=overlay_subtitle if overlay_title else None,
        )
        _finish_job(
            job_id,
            {
                "thumbnail": new_path, "base": new_base or base,
                "version": version, "mode": "img2img" if use_img2img else "reference",
            },
        )
    except Exception as exc:
        _finish_job(job_id, error=str(exc))


@router.post("/overlay")
async def overlay(req: OverlayRequest):
    """Start an overlay job (returns ``{"job_id"}`` immediately).

    (Re)applies overlay text on the base image — same style as long_publish.
    """
    root = _source_dir()
    source = _work_source(req.source, root)
    title = (req.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Provide an overlay title")
    meta = _load_meta(source)
    files = dict(meta.get("files", {}) or {})

    if req.base.strip():
        base = str(_resolve_image_param(req.base.strip(), root))
    else:
        base = files.get("thumbnail_base", "") or files.get("thumbnail", "")
        if not base or not Path(base).expanduser().exists():
            raise HTTPException(
                status_code=400,
                detail="No base image available; compose or upload one first",
            )
        base = str(Path(base).expanduser().resolve())

    job_id = _new_job("overlay", str(source))
    asyncio.create_task(_overlay_worker(job_id, req, source, base, title))
    logger.info("yt_thumbnail_overlay_start", job_id=job_id, source=str(source))
    return {"job_id": job_id}


async def _overlay_worker(
    job_id: str, req: OverlayRequest, source: Path, base: str, title: str
) -> None:
    try:
        meta = _load_meta(source)
        out_dir, stem = _thumb_anchor(source)
        version = int(meta.get("thumbnail_version", 0) or 0)
        # Re-applying on the current versioned base updates that version in
        # place; a base imported from disk (or an older version) gets a new
        # slot so nothing already in the history is overwritten.
        if not version or not Path(base).name.startswith(f"{stem}_thumb_{version}"):
            version = _next_version(out_dir, stem)
        ov = _fill_overlay(req.overlay)
        subtitle = req.subtitle.strip()
        cmd = [_image(), "overlay", base, "--title", title, "-F", "json"]
        if subtitle:
            cmd += ["--subtitle", subtitle]
        cmd = _overlay_opts(
            cmd, ov.fg.strip(), ov.bg.strip(), ov.effect.strip(), ov.style.strip(),
            ov.band_size, ov.size_pct, ov.offset_text, ov.offset_band, ov.position.strip(),
        )
        _job_log(job_id, f"overlay: {title!r}")
        stdout = await _run_and_log(job_id, cmd)
        new_path, _ = _parse_generate_output(stdout)
        if not new_path or not Path(new_path).expanduser().exists():
            raise RuntimeError("output path not found in command output")
        # Overlay reuses the current version slot (same base, new text).
        new_path, renamed_base = _place_thumb(out_dir, stem, new_path, base, version)
        _update_meta_after(source, new_path, renamed_base or base, version,
                           overlay_title=title, overlay_subtitle=subtitle)
        _finish_job(job_id, {"thumbnail": new_path, "base": renamed_base or base})
    except Exception as exc:
        _finish_job(job_id, error=str(exc))


@router.post("/upload-sources")
async def upload_sources(
    source: str = Form(""),
    files: list[UploadFile] = File(...),
):
    """Upload up to 4 source images for multi-image compose.

    Stored next to the video as ``<stem>_src_<k>.<ext>`` (image extensions
    never match the video file lists, so the folder stays clean).
    """
    root = _source_dir()
    src = _resolve_video(source, root) if source.strip() else None
    stem = src.stem if src is not None else DRAFT_STEM
    out_dir = src.parent if src is not None else root

    saved: list[str] = []
    for i, upload in enumerate((files or [])[:4]):
        ext = Path(upload.filename or "").suffix.lower() or ".png"
        if ext not in SOURCE_EXTENSIONS:
            raise HTTPException(
                status_code=400, detail=f"Unsupported image format: {upload.filename}"
            )
        target = out_dir / f"{stem}_src_{i}{ext}"
        if target.exists():
            target = out_dir / f"{stem}_src_{i}_{uuid.uuid4().hex[:6]}{ext}"
        with open(target, "wb") as f:
            f.write(await upload.read())
        saved.append(str(target.resolve()))
    if not saved:
        raise HTTPException(status_code=400, detail="No files uploaded")
    return {"sources": saved}


@router.post("/upload-base")
async def upload_base(
    source: str = Form(""),
    file: UploadFile = File(...),
):
    """Import an external image to use as the overlay base.

    The goal is to apply an overlay title on a hand-made / external image and
    push the result. The file is copied into the video source dir as
    ``<stem>_ext_<id>.<ext>`` so ``/overlay`` and ``/push-thumbnail`` can
    resolve it with the usual containment rules.
    """
    root = _source_dir()
    src = _resolve_video(source, root) if source.strip() else None
    stem = src.stem if src is not None else DRAFT_STEM
    out_dir = src.parent if src is not None else root

    ext = Path(file.filename or "").suffix.lower() or ".png"
    if ext not in SOURCE_EXTENSIONS:
        raise HTTPException(
            status_code=400, detail=f"Unsupported image format: {file.filename}"
        )
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")

    target = out_dir / f"{stem}_ext_{uuid.uuid4().hex[:8]}{ext}"
    target.write_bytes(data)

    from PIL import Image

    try:
        with Image.open(target) as img:
            width, height = img.size
    except Exception:
        target.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400, detail=f"Not a readable image: {file.filename}"
        )

    logger.info(
        "yt_thumbnail_base_upload",
        source=str(src) if src is not None else "",
        path=str(target),
        width=width,
        height=height,
    )
    return {
        "path": str(target.resolve()),
        "name": target.name,
        "width": width,
        "height": height,
    }


@router.post("/upload-thumbnail")
async def upload_thumbnail(
    source: str = Form(""),
    file: UploadFile = File(...),
):
    """Adopt an existing image as the working video's current thumbnail.

    Convenience fallback when the thumbnail is not in the meta — e.g. it was
    composed before a Long Publish run and the sidecar lost it, or it comes
    from another tool. The file is copied next to the video as
    ``<stem>_thumb_<N>`` (``<stem>`` follows the meta source, so a renamed /
    published video reuses its original series) and recorded in
    ``files.thumbnail`` + ``thumbnail_version`` so push works immediately.
    """
    root = _source_dir()
    src = _resolve_video(source, root)
    out_dir, stem = _thumb_anchor(src)

    ext = Path(file.filename or "").suffix.lower() or ".png"
    if ext not in SOURCE_EXTENSIONS:
        raise HTTPException(
            status_code=400, detail=f"Unsupported image format: {file.filename}"
        )
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")

    from PIL import Image

    version = _next_version(out_dir, stem)
    target = out_dir / f"{stem}_thumb_{version}{ext}"
    target.write_bytes(data)
    try:
        with Image.open(target) as img:
            width, height = img.size
    except Exception:
        target.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400, detail=f"Not a readable image: {file.filename}"
        )

    _update_meta_after(src, str(target.resolve()), str(target.resolve()), version)
    logger.info(
        "yt_thumbnail_thumbnail_upload",
        source=str(src), path=str(target), version=version,
        width=width, height=height,
    )
    return {
        "path": str(target.resolve()),
        "name": target.name,
        "version": version,
        "width": width,
        "height": height,
    }


@router.post("/adopt-thumbnail")
async def adopt_thumbnail(req: AdoptRequest):
    """Make an image already on disk the working video's current thumbnail.

    Clicking a version in the history strip should be enough: without this,
    the user had to re-pick the same file in the "Use as thumbnail" input
    before pushing. Nothing is copied — the history file is already
    ``<stem>_thumb_<N>`` — the meta is repointed at it so the Current preview
    and "Push thumbnail" use it.
    """
    root = _source_dir()
    src = _resolve_video(req.source, root)
    if not req.path.strip():
        raise HTTPException(status_code=400, detail="No image chosen")
    image = _resolve_image_param(req.path.strip(), root)
    if not image.is_file():
        raise HTTPException(status_code=400, detail=f"Not a file: {image}")
    if image.suffix.lower() not in SOURCE_EXTENSIONS:
        raise HTTPException(
            status_code=400, detail=f"Unsupported image format: {image.name}"
        )

    from PIL import Image

    try:
        with Image.open(image) as img:
            width, height = img.size
    except Exception:
        raise HTTPException(
            status_code=400, detail=f"Not a readable image: {image.name}"
        )

    # Keep the version the file name advertises; a foreign image (imported or
    # from another tool) keeps the current version so history stays ordered.
    meta = _load_meta(src)
    match = re.search(r"_thumb(?:_overlay)?_(\d+)$", image.stem)
    version = int(match.group(1)) if match else int(meta.get("thumbnail_version") or 0)

    _update_meta_after(src, str(image), str(image), version)
    logger.info(
        "yt_thumbnail_thumbnail_adopt",
        source=str(src), path=str(image), version=version,
        width=width, height=height,
    )
    return {
        "path": str(image),
        "name": image.name,
        "version": version,
        "width": width,
        "height": height,
    }


@router.post("/push-thumbnail")
async def push_thumbnail(req: PushRequest):
    """Push the current (or given) thumbnail to YouTube for this video."""
    root = _source_dir()
    source = _resolve_video(req.source, root)
    meta = _load_meta(source)
    if req.thumbnail.strip():
        thumb = str(_resolve_image_param(req.thumbnail.strip(), root))
    else:
        thumb = (meta.get("files", {}) or {}).get("thumbnail", "")
        if thumb:
            thumb = str(_resolve_image_param(thumb, root))
    if not thumb or not Path(thumb).expanduser().exists():
        raise HTTPException(status_code=400, detail="No thumbnail available to push")
    video_url = meta.get("video_url", "")
    video_id = _extract_video_id(video_url)
    if not video_id:
        raise HTTPException(
            status_code=400,
            detail="No YouTube video ID found for this source; cannot push thumbnail",
        )
    thumb = str(Path(thumb).expanduser().resolve())
    cmd = [_yt(), "thumbnail-set", video_id, "--file", thumb]
    # Use the publish profile recorded in the meta so the API call targets
    # the same channel/credentials the video was uploaded with.
    env = os.environ.copy()
    profile = str(meta.get("profile") or "").strip()
    if profile:
        env["FASTMARKET_PROFILE"] = profile
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode:
        err = stderr.decode(errors="replace").strip()
        raise HTTPException(status_code=500, detail=err or f"Exit code {proc.returncode}")
    return {"ok": True, "video_id": video_id}


def _extract_video_id(url: str) -> str:
    """Extract a YouTube video ID from common URL forms (mirrors long_publish)."""
    if not url:
        return ""
    patterns = [
        r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
        r"youtube\.com.*[?&]v=([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return ""


# ── Frontend ──────────────────────────────────────────────────────────────────

def register(config: dict) -> WebuxPluginManifest:
    del config
    html = (Path(__file__).parent / "frontend.html").read_text(encoding="utf-8")
    return WebuxPluginManifest(
        name="yt_thumbnail",
        tab_label="YT Thumbnail",
        tab_icon="🖼️",
        api_router=router,
        frontend_html=html,
        order=47,
        lazy=True,
        group="Publish",
    )
