"""Music generation jobs for the Sound Lab tab.

ACE Music renders about 6x realtime on an 8 GB card: a 30 s song takes three
minutes, the CLI's 180 s default takes eighteen. A plain request cannot stay
open that long, so a job starts `sound music` in the background, keeps a
bounded tail of its output and lets the page poll `/music/status/<job_id>`.

`acemusic`/`acestep`/`musicgen` are driven through the same CLI the terminal
uses — the tab never imports sound-cli's plugins, it shells out exactly like
the TTS and lipsync cards do.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

_SPAWN_TIMEOUT_FLOOR = 900  # L2 subprocess failsafe (ADR 009)
_MAX_LOG = 20_000  # tail kept for the console
_MAX_STREAM = 400_000  # raw stderr kept for the failure message
MUSIC_MAX_JOBS = 20


def estimate_seconds(engine: str, duration: float | None) -> int | None:
    """Rough wall-clock estimate, or ``None`` when the engine is unknown.

    ACE Music is measured (~6x realtime on an 8 GB RTX 4060 in staged INT4),
    plus a minute of model loading. The other engines are left unestimated
    rather than guessed.
    """
    seconds = float(duration or 0)
    if engine == "acemusic" and seconds:
        return int(seconds * 6) + 60
    return None


def timeout_for(engine: str, duration: float | None) -> int:
    """Per-job subprocess cap: generous for ACE Music, the standard floor else.

    A 600 s song needs about an hour at 6x realtime, so the cap scales instead
    of relying on the 900 s floor.
    """
    seconds = float(duration or 60.0)
    if engine == "acemusic":
        return max(_SPAWN_TIMEOUT_FLOOR, int(seconds * 20) + 600)
    return _SPAWN_TIMEOUT_FLOOR


def build_music_argv(
    sound: str,
    *,
    prompt: str,
    engine: str,
    output: Path,
    duration: float | None = None,
    seed: int | None = None,
    lyrics_path: Path | None = None,
    verbose: bool = True,
) -> list[str]:
    """Build the `sound music` command for one job.

    Lyrics go through a file: they are multi-line and can be long, and the file
    stays next to the song so the run can be reproduced. Without lyrics the
    track is explicitly instrumental (otherwise the engine falls back to its
    own config, which may carry lyrics from a previous run).
    """
    argv = [sound]
    if verbose:
        # Group flag: `sound --verbose music …` streams the engine's stderr, which
        # is the only progress a multi-minute ACE Music run produces.
        argv.append("--verbose")
    argv += [
        "music",
        prompt,
        "--engine",
        engine,
        "--format",
        "json",
        "--output",
        str(output),
    ]
    if duration:
        argv += ["--duration", f"{float(duration):g}"]
    if seed is not None:
        argv += ["--seed", str(int(seed))]
    if lyrics_path is not None:
        argv += ["--lyrics-file", str(lyrics_path)]
    else:
        argv.append("--instrumental")
    return argv


def _json_candidates(text: str):
    """The whole stream first, then every line that starts an object."""
    yield text
    start = text.rfind("\n{")
    while start != -1:
        yield text[start + 1 :]
        start = text.rfind("\n{", 0, start)


def parse_result(stdout: str) -> dict:
    """Read the `sound music --format json` result line."""
    text = (stdout or "").strip()
    if not text:
        raise RuntimeError("sound music printed no result")
    for candidate in _json_candidates(text):
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("path"):
            return data
    raise RuntimeError("sound music finished without a JSON result")


@dataclass
class MusicJob:
    job_id: str
    engine: str
    prompt: str
    duration: float | None
    seed: int | None
    instrumental: bool
    output: str
    timeout: int
    eta_seconds: int | None
    profile: str = ""
    status: str = "running"
    error: str = ""
    log: str = ""
    duration_seconds: float | None = None
    sample_rate: int | None = None
    start_time: float = field(default_factory=time.time)
    end_time: float | None = None
    record: Callable[[dict, bool, str], None] | None = field(
        default=None, repr=False, compare=False
    )
    _stdout: list[str] = field(default_factory=list, repr=False)
    _stderr: str = field(default="", repr=False)

    def to_dict(self) -> dict:
        now = self.end_time or time.time()
        return {
            "job_id": self.job_id,
            "engine": self.engine,
            "prompt": self.prompt,
            "duration": self.duration,
            "seed": self.seed,
            "instrumental": self.instrumental,
            "output": self.output,
            "status": self.status,
            "error": self.error,
            "log": self.log[-4000:],
            "duration_seconds": self.duration_seconds,
            "sample_rate": self.sample_rate,
            "profile": self.profile,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "elapsed": round(now - self.start_time, 1),
            "eta_seconds": self.eta_seconds,
        }


MUSIC_JOBS: dict[str, MusicJob] = {}
# asyncio only keeps a weak reference to a task: without this set the runner can be
# garbage-collected mid-flight and the job would stay "running" forever.
_TASKS: set[asyncio.Task] = set()


def is_busy() -> bool:
    """Cheap, side-effect free probe for the hub's `busy_check`."""
    return any(job.status == "running" for job in MUSIC_JOBS.values())


def get(job_id: str) -> MusicJob | None:
    return MUSIC_JOBS.get(job_id)


def recent(limit: int = 8) -> list[dict]:
    jobs = sorted(MUSIC_JOBS.values(), key=lambda job: job.start_time, reverse=True)
    return [job.to_dict() for job in jobs[:limit]]


def _prune() -> None:
    """Keep the recent list bounded, never dropping a running job."""
    if len(MUSIC_JOBS) <= MUSIC_MAX_JOBS:
        return
    finished = sorted(
        (job for job in MUSIC_JOBS.values() if job.status != "running"),
        key=lambda job: job.start_time,
    )
    for job in finished[: len(MUSIC_JOBS) - MUSIC_MAX_JOBS]:
        MUSIC_JOBS.pop(job.job_id, None)


def _append(job: MusicJob, text: str) -> None:
    if not text:
        return
    job.log += text
    if len(job.log) > _MAX_LOG:
        job.log = job.log[-_MAX_LOG:]


async def _drain(stream, job: MusicJob, *, stdout: bool = False) -> None:
    # The engine's progress can use '\r' without '\n' (torch/vLLM bars); read raw
    # chunks rather than StreamReader.readline(), which raises at 64 KiB.
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        text = chunk.decode(errors="replace")
        if stdout:
            job._stdout.append(text)
        else:
            job._stderr = (job._stderr + text)[-_MAX_STREAM:]
        _append(job, text if stdout else "[err] " + text)


async def _execute(job: MusicJob, argv: list[str]) -> None:
    _append(job, "$ " + " ".join(argv) + "\n")
    env = os.environ.copy()
    if job.profile:
        env["FASTMARKET_PROFILE"] = job.profile
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError:
        job.status = "error"
        job.error = "sound CLI not found in PATH"
        job.end_time = time.time()
        return

    try:
        await asyncio.wait_for(
            asyncio.gather(
                _drain(process.stdout, job, stdout=True),
                _drain(process.stderr, job),
                process.wait(),
            ),
            timeout=job.timeout,
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        job.status = "error"
        job.error = f"sound music killed after {job.timeout}s — too slow or hung"
        job.end_time = time.time()
        return

    job.end_time = time.time()
    if process.returncode != 0:
        job.status = "error"
        job.error = job._stderr.strip()[-800:] or (
            f"sound music exited {process.returncode}"
        )
        return

    try:
        result = parse_result("".join(job._stdout))
    except RuntimeError as exc:
        job.status = "error"
        job.error = str(exc)
        return

    job.status = "done"
    job.output = str(result.get("path") or job.output)
    job.duration_seconds = result.get("duration_secs")
    job.sample_rate = result.get("sample_rate")


async def _run(job: MusicJob, argv: list[str]) -> None:
    try:
        await _execute(job, argv)
    except Exception as exc:  # noqa: BLE001 - surfaced in the UI
        job.status = "error"
        job.error = f"{type(exc).__name__}: {exc}"
        job.end_time = time.time()
    finally:
        if job.record is not None:
            entry = {
                "id": job.job_id,
                "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(job.start_time)),
                "engine": f"music:{job.engine}",
                "text": job.prompt[:120],
                "output": job.output,
            }
            try:
                job.record(entry, job.status == "done", job.log)
            except Exception:  # noqa: BLE001 - logging must never fail a job
                pass


def run_music(
    *,
    sound: str,
    prompt: str,
    engine: str,
    output: Path,
    duration: float | None = None,
    seed: int | None = None,
    lyrics_path: Path | None = None,
    profile: str = "",
    verbose: bool = True,
    record: Callable[[dict, bool, str], None] | None = None,
) -> MusicJob:
    """Register a job, start it in the background and return it immediately."""
    job = MusicJob(
        job_id=str(uuid.uuid4()),
        engine=engine,
        prompt=prompt,
        duration=duration,
        seed=seed,
        instrumental=lyrics_path is None,
        output=str(output),
        timeout=timeout_for(engine, duration),
        eta_seconds=estimate_seconds(engine, duration),
        profile=profile,
        record=record,
    )
    MUSIC_JOBS[job.job_id] = job
    _prune()
    argv = build_music_argv(
        sound,
        prompt=prompt,
        engine=engine,
        output=output,
        duration=duration,
        seed=seed,
        lyrics_path=lyrics_path,
        verbose=verbose,
    )
    task = asyncio.create_task(_run(job, argv))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return job
