"""YouTube Lab mass-transcription pipeline.

Per URL:
1. YouTube captions via ``youtube get-transcript <url> --format json``
   (fast, no download, no GPU).
2. Fallback (or forced): download the audio with yt-dlp, then transcribe it
   through ``sound transcribe --engine <engine>`` — the most complete engine
   gateway in the repo (tinyasr, local faster-whisper, groq, cloudflare,
   modal, auto).

Runs sequentially: local TinyASR / faster-whisper share CPU/GPU and two
concurrent transcriptions would thrash. One job at a time is enforced by the
plugin's busy guard.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from common import structlog

logger = structlog.get_logger(__name__)

# Engines exposed by `sound transcribe --engine`.
ENGINES: tuple[str, ...] = ("auto", "tinyasr", "local", "groq", "cloudflare", "modal")
# Method: captions first then fallback engine, captions only, or always engine.
METHODS: tuple[str, ...] = ("captions_first", "captions_only", "engine")

CAPTIONS_TIMEOUT_S = 120
DOWNLOAD_TIMEOUT_S = 600
TRANSCRIBE_TIMEOUT_S = 1800

_VIDEO_ID = r"[A-Za-z0-9_-]{11}"
_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?"
    rf"(?:youtube\.com/(?:watch\?[^\s]*?\bv={_VIDEO_ID}"
    rf"|shorts/{_VIDEO_ID}"
    rf"|live/{_VIDEO_ID}"
    rf"|embed/{_VIDEO_ID})"
    rf"|youtu\.be/{_VIDEO_ID})"
)
# One capture group per alternative, in the same order as _URL_RE.
_ID_PATTERNS = (
    re.compile(rf"youtube\.com/watch\?[^\s]*?\bv=({_VIDEO_ID})"),
    re.compile(rf"youtube\.com/shorts/({_VIDEO_ID})"),
    re.compile(rf"youtube\.com/live/({_VIDEO_ID})"),
    re.compile(rf"youtube\.com/embed/({_VIDEO_ID})"),
    re.compile(rf"youtu\.be/({_VIDEO_ID})"),
)


def extract_id(url: str) -> str | None:
    """Extract a video id from a URL or a bare URL match."""
    for pattern in _ID_PATTERNS:
        match = pattern.search(url)
        if match:
            return match.group(1)
    return None


def _normalize_url(url: str) -> str:
    url = url.strip().strip("<>()[]{}\"'")
    if not re.match(r"^https?://", url):
        url = "https://" + url
    return url


@dataclass
class Item:
    url: str
    video_id: str
    status: str = "pending"  # pending | running | done | error | skipped
    title: str = ""
    transcript: str = ""
    source: str = ""  # captions | tinyasr | local | groq | ...
    error: str = ""
    step: str = ""  # captions | downloading | transcribing
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "video_id": self.video_id,
            "status": self.status,
            "title": self.title,
            "source": self.source,
            "chars": len(self.transcript),
            "error": self.error,
            "step": self.step,
        }


@dataclass
class Job:
    job_id: str
    method: str
    engine: str
    language: str
    model: str
    profile: str = ""
    items: list[Item] = field(default_factory=list)
    status: str = "running"
    error: str = ""
    current: str = ""
    start_time: float = field(default_factory=time.time)
    end_time: float | None = None

    @property
    def total(self) -> int:
        return sum(1 for item in self.items if item.status != "skipped")

    @property
    def finished(self) -> int:
        return sum(1 for item in self.items if item.status in ("done", "error"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "error": self.error,
            "method": self.method,
            "engine": self.engine,
            "language": self.language,
            "model": self.model,
            "total": self.total,
            "done": self.finished,
            "succeeded": sum(1 for item in self.items if item.status == "done"),
            "failed": sum(1 for item in self.items if item.status == "error"),
            "current": self.current,
            "items": [item.to_dict() for item in self.items],
            "text": build_output(self),
            "elapsed_seconds": round((self.end_time or time.time()) - self.start_time, 1),
        }


def parse_input(text: str) -> list[Item]:
    """Parse pasted text into ordered, deduplicated items.

    Every non-empty line that yields no YouTube URL becomes an error item so
    invalid input is visible in the UI instead of silently disappearing.
    Duplicate video ids become skipped items pointing at the first occurrence.
    """
    items: list[Item] = []
    seen: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matches = [m for m in _URL_RE.finditer(line) if extract_id(m.group(0))]
        if not matches:
            items.append(
                Item(
                    url=line,
                    video_id="",
                    status="error",
                    error="Not a recognized YouTube URL",
                    raw=line,
                )
            )
            continue
        for match in matches:
            url = _normalize_url(match.group(0))
            video_id = extract_id(url)
            if not video_id:
                continue
            if video_id in seen:
                items.append(
                    Item(
                        url=url,
                        video_id=video_id,
                        status="skipped",
                        error=f"Duplicate of {seen[video_id]}",
                    )
                )
                continue
            seen[video_id] = url
            items.append(Item(url=url, video_id=video_id))
    return items


def build_output(job: Job) -> str:
    """Combined copy-paste text: one block per successful video, then failures."""
    blocks: list[str] = []
    failed: list[Item] = []
    for item in job.items:
        if item.status == "done":
            title = item.title or item.video_id
            blocks.append(f"## {title}\n{item.url}\n\n{item.transcript}\n")
        elif item.status == "error":
            failed.append(item)
    text = "\n---\n\n".join(blocks)
    if not text:
        text = ""
    elif blocks:
        text = text.rstrip("\n") + "\n"
    if failed:
        lines = [f"> ⚠ Failed:"] + [f"> - {item.url} — {item.error}" for item in failed]
        note = "\n".join(lines) + "\n"
        text = f"{text}\n{note}" if text else note
    return text


def _tail(text: str, limit: int = 400) -> str:
    text = " ".join((text or "").split())
    return text[-limit:] if len(text) > limit else text


def _tool(name: str, fallback: str | None = None) -> str:
    return shutil.which(name) or fallback or name


def _job_env(job: Job) -> dict[str, str]:
    env = os.environ.copy()
    if job.profile:
        env["FASTMARKET_PROFILE"] = job.profile
    return env


async def _run_cmd(cmd: list[str], timeout: int, env: dict[str, str]) -> tuple[int, str, str]:
    """Run a subprocess, returning (returncode, stdout, stderr). 124 on timeout."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", f"killed after {timeout}s"


# ── Per-step implementations ─────────────────────────────────────────────────


class StepError(RuntimeError):
    pass


async def _fetch_captions(item: Item, env: dict[str, str]) -> tuple[str, str]:
    """Return (title, transcript) from YouTube captions or raise StepError."""
    rc, out, err = await _run_cmd(
        [_tool("youtube"), "get-transcript", item.url, "--format", "json"],
        CAPTIONS_TIMEOUT_S,
        env,
    )
    if rc != 0:
        # Last error line is the ClickException message.
        lines = [line.strip() for line in (err or out).splitlines() if line.strip()]
        detail = lines[-1] if lines else f"exit {rc}"
        raise StepError(detail.replace("Error: ", ""))
    payload = None
    for line in reversed(out.strip().splitlines()):
        try:
            payload = json.loads(line)
            break
        except json.JSONDecodeError:
            continue
    if not isinstance(payload, dict):
        raise StepError("unexpected get-transcript output")
    transcript = str(payload.get("transcript") or "").strip()
    if not transcript:
        raise StepError("empty transcript")
    return str(payload.get("title") or ""), transcript


async def _download_audio(item: Item, tmpdir: Path, env: dict[str, str]) -> tuple[Path, str]:
    """Download bestaudio as mp3 into tmpdir via yt-dlp; return (path, title)."""
    out_tmpl = str(tmpdir / "audio.%(ext)s")
    cmd = [
        _tool("yt-dlp"),
        "-f", "bestaudio/best",
        "-x", "--audio-format", "mp3",
        "--no-playlist", "--no-progress", "--no-warnings",
        "--write-info-json",
        "-o", out_tmpl,
        item.url,
    ]
    rc, out, err = await _run_cmd(cmd, DOWNLOAD_TIMEOUT_S, env)
    if rc != 0:
        raise StepError(f"download failed: {_tail(err or out)}")
    files = sorted(tmpdir.glob("*.mp3"))
    if not files:
        audio = [p for p in tmpdir.iterdir() if p.is_file() and p.suffix.lower() not in (".json", ".part")]
        if not audio:
            raise StepError("download failed: no audio file produced")
        files = sorted(audio)
    title = ""
    info_path = tmpdir / "audio.info.json"
    if info_path.exists():
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
            title = str(info.get("title") or "")
        except Exception:
            pass
    return files[0], title


async def _transcribe_audio(audio: Path, job: Job, env: dict[str, str]) -> str:
    cmd = [
        _tool("sound"), "transcribe", str(audio),
        "-F", "text",
        "-e", job.engine,
        "-l", job.language or "auto",
    ]
    if job.model and job.engine in ("auto", "local", "modal"):
        cmd += ["-m", job.model]
    rc, out, err = await _run_cmd(cmd, TRANSCRIBE_TIMEOUT_S, env)
    if rc != 0:
        detail = _tail(err) or _tail(out) or f"exit {rc}"
        raise StepError(f"transcribe failed: {detail}")
    text = out.strip()
    if not text:
        raise StepError("transcribe failed: empty transcript")
    return text


# ── Job runner ───────────────────────────────────────────────────────────────


async def _process_item(item: Item, job: Job, env: dict[str, str]) -> None:
    item.status = "running"
    caption_error: str | None = None

    if job.method in ("captions_first", "captions_only"):
        item.step = "captions"
        job.current = f"{item.url} — captions"
        try:
            title, transcript = await _fetch_captions(item, env)
            item.title = title
            item.transcript = transcript
            item.source = "captions"
            item.step = ""
            item.status = "done"
            return
        except StepError as exc:
            caption_error = str(exc)
            if job.method == "captions_only":
                item.status = "error"
                item.step = ""
                item.error = f"no captions: {caption_error}"
                return

    tmpdir = Path(tempfile.mkdtemp(prefix="ytlab-"))
    try:
        item.step = "downloading"
        job.current = f"{item.url} — downloading audio"
        try:
            audio, title = await _download_audio(item, tmpdir, env)
        except Exception as exc:  # noqa: BLE001 - surfaced per item
            item.status = "error"
            item.step = ""
            item.error = str(exc) if isinstance(exc, StepError) else f"download failed: {exc}"
            if caption_error:
                item.error = f"no captions ({caption_error}); {item.error}"
            return
        if title and not item.title:
            item.title = title

        item.step = "transcribing"
        job.current = f"{item.url} — transcribing ({job.engine})"
        try:
            transcript = await _transcribe_audio(audio, job, env)
        except Exception as exc:  # noqa: BLE001 - surfaced per item
            item.status = "error"
            item.step = ""
            item.error = str(exc) if isinstance(exc, StepError) else f"transcribe failed: {exc}"
            if caption_error:
                item.error = f"no captions ({caption_error}); {item.error}"
            return
        item.transcript = transcript
        item.source = job.engine
        item.step = ""
        item.status = "done"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def run_job(job: Job) -> None:
    env = _job_env(job)
    try:
        for item in job.items:
            if item.status == "skipped":
                continue
            if item.status == "error":  # invalid URL line
                continue
            try:
                await _process_item(item, job, env)
            except Exception as exc:  # noqa: BLE001 - never abort the batch
                logger.warning("youtube_lab_item_failed", url=item.url, error=str(exc))
                item.status = "error"
                item.step = ""
                item.error = str(exc)
    finally:
        job.current = ""
        job.status = "done"
        job.end_time = time.time()


def new_job(
    text: str,
    *,
    method: str = "captions_first",
    engine: str = "tinyasr",
    language: str = "auto",
    model: str = "medium",
    profile: str = "",
) -> Job:
    return Job(
        job_id=str(uuid.uuid4()),
        method=method,
        engine=engine,
        language=language or "auto",
        model=model or "medium",
        profile=profile,
        items=parse_input(text),
    )
