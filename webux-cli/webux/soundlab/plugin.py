from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from common.core.config import load_common_config, load_tool_config
from common.core.paths import get_tool_cache_dir
from common.core.profile import resolve_profile
from core.security import _assert_path_safe
from webux.soundlab import music

router = APIRouter()

_SPAWN_TIMEOUT_S = 900  # L2 subprocess failsafe per fast-market ADR 009

_ENGINE_LINE_RE = re.compile(r"--engine\s*\[([^\]]+)\]")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_MIME = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
_IMAGE_MAX_BYTES = 20 * 1024 * 1024


def _sound() -> str:
    return shutil.which("sound") or "sound"


def _workdir() -> Path:
    workdir = load_common_config().get("workdir")
    if not workdir:
        raise HTTPException(
            status_code=400,
            detail="workdir not set in common config — run: toolsetup workdir init <path>",
        )
    return Path(workdir).expanduser()


# Running generation jobs (for busy_check; single POST at a time keeps
# VRAM exclusive — two TTS models loading simultaneously would OOM an 8 GB card).
_jobs: set[str] = set()

# Debug ring buffer: one entry per generation attempt with its CLI output.
_LOGS: list[dict] = []
_LOGS_MAX = 50
_LOG_ENTRY_MAX_CHARS = 40000


def _clip_log(log: str) -> str:
    return log[-_LOG_ENTRY_MAX_CHARS:] if len(log) > _LOG_ENTRY_MAX_CHARS else log


def _record_log(entry: dict, ok: bool, log: str) -> None:
    entry.update(ok=ok, log=_clip_log(log), done_ts=time.time())
    _LOGS.insert(0, entry)
    del _LOGS[_LOGS_MAX:]


def _is_busy() -> bool:
    # Shared with the hub's toolbar lock: TTS, lipsync and music jobs all hold the
    # GPU, so the profile switcher must stay disabled while any of them runs.
    return bool(_jobs) or music.is_busy()


class GenerateRequest(BaseModel):
    engine: str
    text: str
    voice: str = ""
    language: str | None = None
    speed: float | None = None
    exaggeration: float | None = None
    accelerate: float | None = None
    clone: str | None = None
    ref_text: str | None = None


# ── Introspection API ────────────────────────────────────────────────────────


def _sound_config() -> dict:
    try:
        return load_tool_config("sound")
    except Exception:
        return {}  # unfiled profile config: the CLI holds its own defaults


async def _cli_choices(argv: list[str], label: str) -> list[str]:
    """Engine names parsed from a CLI command's `--engine [...]` help line."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, "--help",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode != 0:
            raise HTTPException(
                status_code=500,
                detail=(stderr.decode(errors="replace") or f"exit {proc.returncode}")[-500:],
            )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail=f"{label} --help timed out")
    match = _ENGINE_LINE_RE.search(_ANSI_RE.sub("", stdout.decode(errors="replace")))
    if not match:
        raise HTTPException(
            status_code=500,
            detail=f"Could not parse engine choices from '{label} --help'",
        )
    return [e for e in match.group(1).split("|") if e]


@router.get("/engines")
async def engines():
    """Available TTS engines (parsed from `sound speak --help`) + profile config."""
    names = await _cli_choices([_sound(), "speak"], "sound speak")
    return {"engines": names, "config": _sound_config()}


# ── Generation API ───────────────────────────────────────────────────────────


@router.post("/generate")
async def generate(req: GenerateRequest):
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="text is required")
    if len(_jobs) >= 1:
        raise HTTPException(status_code=409, detail="A generation is already running")

    out_dir = _workdir() / "soundlab"
    out_path = out_dir / f"tts_{time.strftime('%Y%m%d_%H%M%S')}.wav"
    out_dir.mkdir(parents=True, exist_ok=True)

    argv = [_sound(), "speak", req.text, "--engine", req.engine, "--format", "json", "--output", str(out_path)]
    if req.voice.strip():
        argv += ["--voice", req.voice.strip()]
    if req.language:
        argv += ["--language", req.language]
    if req.speed is not None:
        argv += ["--speed", str(req.speed)]
    if req.exaggeration is not None:
        argv += ["--exaggeration", str(req.exaggeration)]
    if req.accelerate is not None:
        argv += ["--accelerate", str(req.accelerate)]
    if req.clone:
        clone = Path(req.clone).expanduser()
        if not clone.is_file():
            raise HTTPException(status_code=400, detail=f"clone file not found: {clone}")
        argv += ["--clone", str(clone.resolve())]
    if req.ref_text:
        argv += ["--ref-text", req.ref_text]

    job_id = f"gen_{time.time()}"
    _jobs.add(job_id)
    entry = {
        "id": job_id,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "engine": req.engine,
        "text": req.text[:120],
        "output": str(out_path),
        "ok": False,
        "done_ts": None,
        "log": "",
    }
    p: asyncio.subprocess.Process | None = None
    stdout = b""
    stderr = b""
    try:
        p = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await asyncio.wait_for(p.communicate(), timeout=_SPAWN_TIMEOUT_S)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
            log = f"sound speak killed after {_SPAWN_TIMEOUT_S}s — engine too slow or hung"
            _record_log(entry, ok=False, log=log)
            raise HTTPException(status_code=504, detail=log)
        combined = (
            "── stderr ──────────────────────────────\n"
            + stderr.decode(errors="replace")
            + ("\n── stdout ──────────────────────────────\n" if stdout else "")
            + stdout.decode(errors="replace")
        ).strip()
        if p.returncode != 0:
            _record_log(entry, ok=False, log=combined)
            raise HTTPException(
                status_code=500,
                detail=(stderr.decode(errors="replace").strip() or f"sound speak exited {p.returncode}")[-1000:],
            )
        if not out_path.exists():
            _record_log(entry, ok=False, log=combined)
            raise HTTPException(
                status_code=500,
                detail=(stderr.decode(errors="replace").strip() or "no output file was produced")[-500:],
            )
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="sound CLI not found in PATH")
    finally:
        _jobs.discard(job_id)

    _record_log(entry, ok=True, log=combined)
    return {
        "output": str(out_path),
        "engine": req.engine,
        "text": req.text,
        "ts": out_path.stat().st_mtime,
        "job_id": job_id,
        "log": entry["log"],
    }


# ── Debug log API ────────────────────────────────────────────────────────────


@router.get("/logs")
async def logs():
    """Recent generation attempts with their full `sound speak` output."""
    return {"entries": _LOGS}


@router.delete("/logs")
async def clear_logs():
    _LOGS.clear()
    return {"ok": True}


# ── Audio preview API ────────────────────────────────────────────────────────


@router.get("/preview")
async def preview(path: str = Query(...)):
    p = Path(path).expanduser().resolve()
    _assert_path_safe(p, [_workdir()])
    if not p.exists():
        raise HTTPException(status_code=404, detail="File not found")
    mime = _MIME.get(p.suffix.lower(), "application/octet-stream")
    return FileResponse(str(p), media_type=mime, headers={"Cache-Control": "no-store"})


# ── Talking-head (SadTalker) API ─────────────────────────────────────────────


class LipsyncRequest(BaseModel):
    photo: str
    audio: str


def _video() -> str:
    return shutil.which("video") or "video"


@router.post("/upload-image")
async def upload_image(file: UploadFile = File(...)):
    """Store a face image inside workdir/soundlab/images and return its path."""
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in _IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported image type {suffix!r} — use png, jpg, jpeg or webp",
        )
    data = await file.read()
    if len(data) > _IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Image larger than 20 MB")
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")

    img_dir = _workdir() / "soundlab" / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    out = img_dir / f"face_{time.strftime('%Y%m%d_%H%M%S')}{suffix}"
    out.write_bytes(data)
    return {"path": str(out), "size": len(data), "filename": file.filename}


@router.post("/lipsync")
async def lipsync(req: LipsyncRequest):
    photo = Path(req.photo).expanduser().resolve()
    audio = Path(req.audio).expanduser().resolve()
    for label, p in (("photo", photo), ("audio", audio)):
        _assert_path_safe(p, [_workdir()])
        if not p.exists():
            raise HTTPException(status_code=404, detail=f"{label} not found: {p}")

    out_dir = _workdir() / "soundlab"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"talking_{time.strftime('%Y%m%d_%H%M%S')}.mp4"

    argv = [
        _video(), "lipsync", str(photo), str(audio),
        "--output", str(out_path), "--format", "json", "--verbose",
    ]

    job_id = f"lip_{time.time()}"
    _jobs.add(job_id)  # shared with /generate: SadTalker and TTS models fight for the GPU
    entry = {
        "id": job_id,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "engine": "sadtalker",
        "text": f"{photo.name} + {audio.name}",
        "output": str(out_path),
        "ok": False,
        "done_ts": None,
        "log": "",
    }
    p: asyncio.subprocess.Process | None = None
    stdout = b""
    stderr = b""
    try:
        p = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await asyncio.wait_for(p.communicate(), timeout=_SPAWN_TIMEOUT_S)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
            log = f"video lipsync killed after {_SPAWN_TIMEOUT_S}s — too slow or hung"
            _record_log(entry, ok=False, log=log)
            raise HTTPException(status_code=504, detail=log)
        combined = (
            "── stderr ──────────────────────────────\n"
            + stderr.decode(errors="replace")
            + ("\n── stdout ──────────────────────────────\n" if stdout else "")
            + stdout.decode(errors="replace")
        ).strip()
        if p.returncode != 0:
            _record_log(entry, ok=False, log=combined)
            raise HTTPException(
                status_code=500,
                detail=(stderr.decode(errors="replace").strip() or f"video lipsync exited {p.returncode}")[-1000:],
            )
        if not out_path.exists():
            _record_log(entry, ok=False, log=combined)
            raise HTTPException(
                status_code=500,
                detail=(stderr.decode(errors="replace").strip() or "no output video was produced")[-500:],
            )
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="video CLI not found in PATH")
    finally:
        _jobs.discard(job_id)

    _record_log(entry, ok=True, log=combined)
    return {
        "output": str(out_path),
        "photo": str(photo),
        "audio": str(audio),
        "ts": out_path.stat().st_mtime,
        "job_id": job_id,
        "log": entry["log"],
    }

# ── Music API ────────────────────────────────────────────────────────────────


class MusicRequest(BaseModel):
    engine: str
    prompt: str
    lyrics: str = ""
    duration: float | None = None
    seed: int | None = None
    instrumental: bool = False
    profile: str = ""


def _acemusic_readiness(cfg: dict) -> dict:
    """Cheap "can ACE Music run" check, without spawning the model stack.

    The authoritative report is `GET /music/acemusic` (`sound models status`);
    this one only stats the venv and the weights, so the page can warn *before*
    a user waits twenty minutes for a run that had no model to load.
    """
    section = cfg.get("acemusic") or {}
    default_venv = Path.home() / ".venvs" / "fast-market-acemusic"
    default_python = (
        default_venv / "Scripts" / "python.exe"
        if os.name == "nt"
        else default_venv / "bin" / "python"
    )
    python = Path(section.get("python") or default_python).expanduser()
    models = Path(
        section.get("models") or get_tool_cache_dir("sound") / "acemusic" / "models"
    ).expanduser()

    missing: list[str] = []
    if not python.is_file():
        missing.append("inference environment")
    if not any(
        (models / folder / "config.json").is_file()
        for folder in ("lm-int4", "lm-int8", "lm")
    ):
        missing.append("language model")
    for folder in ("dit", "decoder"):
        if not (models / folder / "config.json").is_file():
            missing.append(f"{folder} weights")

    return {
        "ready": not missing,
        "missing": missing,
        "python": str(python),
        "models": str(models),
        "command": "sound models download acemusic --install",
        "timeout": section.get("timeout") or 1800,
        "precision": section.get("precision") or "auto",
        "staged": section.get("staged", "auto"),
    }


_ACE_DETAIL_TTL = 30.0
_ACE_DETAIL: dict = {"ts": 0.0, "data": None}


@router.get("/music/engines")
async def music_engines():
    """Available music engines (parsed from `sound music --help`) + config."""
    names = await _cli_choices([_sound(), "music"], "sound music")
    cfg = _sound_config()
    payload: dict = {
        "engines": names,
        "config": cfg,
        "default": cfg.get("default_music_engine") or "acemusic",
    }
    if "acemusic" in names:
        payload["acemusic"] = _acemusic_readiness(cfg)
    return payload


@router.get("/music/acemusic")
async def acemusic_detail():
    """Full `sound models status acemusic` report, cached for 30 seconds."""
    now = time.time()
    if _ACE_DETAIL["data"] is not None and now - _ACE_DETAIL["ts"] < _ACE_DETAIL_TTL:
        return _ACE_DETAIL["data"]

    try:
        proc = await asyncio.create_subprocess_exec(
            _sound(), "models", "status", "acemusic", "--format", "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="sound models status timed out")
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="sound CLI not found in PATH")

    text = stdout.decode(errors="replace").strip()
    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=(stderr.decode(errors="replace").strip() or f"exit {proc.returncode}")[-800:],
        )
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail="unreadable `sound models status` output")

    _ACE_DETAIL.update(ts=now, data=data)
    return data


@router.post("/music")
async def music_generate(req: MusicRequest):
    """Start a music job; the page polls /music/status/<job_id>.

    A two-to-twenty minute ACE Music run cannot be one HTTP request, and the GPU
    takes one model at a time, so this shares the TTS/lipsync busy guard.
    """
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    if req.duration is not None and not 3 <= float(req.duration) <= 600:
        raise HTTPException(
            status_code=400, detail="duration must be between 3 and 600 seconds"
        )
    if _is_busy():
        raise HTTPException(
            status_code=409,
            detail="A generation is already running — this GPU runs one model at a time",
        )

    out_dir = _workdir() / "soundlab"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", req.engine.lower()).strip("-") or "music"
    output = out_dir / f"music_{slug}_{stamp}.wav"

    lyrics = "" if req.instrumental else (req.lyrics or "").strip()
    lyrics_path = None
    if lyrics:
        lyrics_path = out_dir / f"lyrics_{stamp}.txt"
        lyrics_path.write_text(lyrics, encoding="utf-8")

    job = music.run_music(
        sound=_sound(),
        prompt=prompt,
        engine=req.engine,
        output=output,
        duration=req.duration,
        seed=req.seed,
        lyrics_path=lyrics_path,
        profile=req.profile or resolve_profile(),
        record=_record_log,
    )
    return {
        "job_id": job.job_id,
        "output": str(output),
        "eta_seconds": job.eta_seconds,
        "timeout": job.timeout,
        "instrumental": job.instrumental,
    }


@router.get("/music/status/{job_id}")
async def music_status(job_id: str):
    job = music.get(job_id)
    if job is None:
        # Terminal answer so a page never polls a 404 forever after a restart.
        return {
            "job_id": job_id,
            "status": "done",
            "gone": True,
            "error": "server restarted before this job finished",
            "log": "",
        }
    return job.to_dict()


@router.get("/music/recent")
async def music_recent(limit: int = Query(8, ge=1, le=20)):
    return {"jobs": music.recent(limit)}
