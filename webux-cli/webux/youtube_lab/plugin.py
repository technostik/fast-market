"""YouTube Lab — mass-transcribe YouTube videos and Shorts.

One textarea in, one textarea out. Captions are tried first when available;
missing captions fall back to downloading the audio and transcribing it with
the engine the user picked (TinyASR by default, or Whisper, Groq, Cloudflare,
Modal, auto). ``sound transcribe`` is the single engine gateway so this plugin
does not add yet another transcription implementation.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from common.core.profile import resolve_profile
from webux.youtube_lab import pipeline
from webux.youtube_lab.pipeline import ENGINES, METHODS

router = APIRouter()

_ENGINE_INFO = {
    "tinyasr": ("TinyASR (local)", "Local TinyASR — fr/en, fast on CPU"),
    "local": ("Whisper (local)", "Local faster-whisper — slower, any language"),
    "groq": ("Groq", "Hosted whisper-large-v3-turbo — needs GROQ_API_KEY"),
    "cloudflare": ("Cloudflare", "Workers AI whisper — needs Cloudflare credentials"),
    "modal": ("Modal", "Remote faster-whisper on Modal"),
    "auto": ("Auto", "groq → cloudflare → local, first available"),
}
_METHOD_LABELS = {
    "captions_first": "Captions → fallback engine",
    "captions_only": "Captions only",
    "engine": "Always transcribe (download + engine)",
}

_jobs: dict[str, pipeline.Job] = {}
_jobs_order: list[str] = []


def _is_busy() -> bool:
    """Cheap, side-effect-free busy probe for the hub toolbar lock."""
    return any(job.status == "running" for job in _jobs.values())


def _repo_dotenv_keys() -> dict[str, str]:
    """Best-effort read of the repo-root .env (sound-cli loads the same file)."""
    path = Path(__file__).resolve().parents[3] / ".env"
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'\"")
    except OSError:
        pass
    return values


def _has_env(key: str, dotenv: dict[str, str]) -> bool:
    return bool(os.environ.get(key) or dotenv.get(key))


def _engine_readiness() -> dict[str, bool]:
    dotenv = _repo_dotenv_keys()
    sound = bool(shutil.which("sound"))
    tinyasr = False
    if sound:
        try:
            from common.stt.tinyasr import find_binary

            find_binary()
            tinyasr = True
        except Exception:
            tinyasr = False
    local = importlib.util.find_spec("faster_whisper") is not None
    groq = _has_env("GROQ_API_KEY", dotenv)
    cloudflare = _has_env("CLOUDFLARE_ACCOUNT_ID", dotenv) and _has_env(
        "CLOUDFLARE_API_TOKEN", dotenv
    )
    modal = importlib.util.find_spec("modal") is not None
    return {
        "tinyasr": tinyasr,
        "local": local,
        "groq": groq,
        "cloudflare": cloudflare,
        "modal": modal,
        "auto": sound and (local or groq or cloudflare),
    }


@router.get("/engines")
async def engines():
    readiness = _engine_readiness()
    youtube = bool(shutil.which("youtube"))
    return {
        "engines": [
            {
                "id": engine,
                "label": _ENGINE_INFO[engine][0],
                "hint": _ENGINE_INFO[engine][1],
                "ready": bool(readiness.get(engine, False)),
            }
            for engine in ENGINES
        ],
        "methods": [
            {"id": method, "label": _METHOD_LABELS[method]} for method in METHODS
        ],
        "captions_ready": youtube,
    }


class TranscribeRequest(BaseModel):
    urls: str
    method: str = "captions_first"
    engine: str = "tinyasr"
    language: str = "auto"
    model: str = "medium"


@router.post("/transcribe")
async def transcribe(req: TranscribeRequest):
    method = (req.method or "captions_first").strip().lower()
    engine = (req.engine or "tinyasr").strip().lower()
    if method not in METHODS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown method {req.method!r}; expected one of {', '.join(METHODS)}",
        )
    if engine not in ENGINES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown engine {req.engine!r}; expected one of {', '.join(ENGINES)}",
        )
    if _is_busy():
        raise HTTPException(status_code=409, detail="A YouTube Lab job is already running")

    job = pipeline.new_job(
        req.urls,
        method=method,
        engine=engine,
        language=(req.language or "auto").strip() or "auto",
        model=(req.model or "medium").strip() or "medium",
        profile=resolve_profile(),
    )
    if not any(item.video_id for item in job.items):
        raise HTTPException(
            status_code=400,
            detail="No valid YouTube URL found (watch, youtu.be or /shorts/).",
        )

    _jobs[job.job_id] = job
    _jobs_order.append(job.job_id)
    # Keep the in-memory history bounded.
    while len(_jobs_order) > 20:
        old = _jobs_order.pop(0)
        _jobs.pop(old, None)

    asyncio.create_task(pipeline.run_job(job))
    return {"job_id": job.job_id, "total": job.total}


@router.get("/status/{job_id}")
async def status(job_id: str):
    job = _jobs.get(job_id)
    if job is None:
        # Terminal answer so a page never polls a 404 forever after a restart.
        return {"status": "done", "gone": True, "text": "", "items": [], "total": 0, "done": 0}
    return job.to_dict()
