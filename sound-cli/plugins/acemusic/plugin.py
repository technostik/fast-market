from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import torch

from common.core.paths import get_tool_cache_dir
from plugins.base import MusicGenPlugin

REPO_URL = "https://github.com/ACE-Music/ACE-Music-V1-Flash"
RELEASE_TAG = "v0.1.2"
SAMPLE_RATE = 48_000
# ``sound music --instrumental`` passes this; ACE Music spells an instrumental as
# empty lyrics, and would otherwise treat the tag as a literal lyric line.
INSTRUMENTAL = "[Instrumental]"
# The project caps a song at ten minutes; anything above is the same as 600.
MAX_DURATION = 600.0

# Language-model folder in the models directory, by precision. ``lm-int4`` and
# ``lm-int8`` are the compressed-tensors checkpoints vLLM reads; ``lm`` is BF16.
LM_FOLDERS = {"int4": "lm-int4", "int8": "lm-int8", "bf16": "lm"}
LM_BITS = {"int4": 4, "int8": 8, "bf16": 16}
LM_BACKENDS = ("vllm", "transformers", "nanovllm")

_TRUE = {"true", "yes", "on", "1"}
_FALSE = {"false", "no", "off", "0", "none"}

# Fallback interpreters for building the inference environment when this CLI runs
# on conda, whose libstdc++ predates what the CUDA stack links against.
SYSTEM_PYTHONS = ("/usr/bin/python3.12", "/usr/bin/python3")

MODELS_REMOTE = "ACE-Music/ACE-Music-V1-Flash"


def _section(config: dict) -> dict:
    return config.get("acemusic", {}) or {}


def tool_dir() -> Path:
    """Everything this engine owns: ``<sound cache>/acemusic/``."""
    return get_tool_cache_dir("sound") / "acemusic"


def default_venv_dir() -> Path:
    """The inference environment, beside the other engines' side venvs.

    Isolated on purpose: ACE Music needs ``torch>=2.14`` and ``transformers>=5.20``,
    which cannot coexist with the rest of sound-agent in one environment.
    """
    return Path.home() / ".venvs" / "fast-market-acemusic"


def source_dir() -> Path:
    """The checked-out source the inference environment is built from."""
    return tool_dir() / "src"


def venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def models_dir(config: dict) -> Path:
    value = _section(config).get("models")
    return Path(value).expanduser() if value else tool_dir() / "models"


def sessions_dir(config: dict) -> Path:
    value = _section(config).get("sessions")
    return Path(value).expanduser() if value else tool_dir() / "sessions"


def vram_gb() -> float:
    """Memory of the first CUDA device, or 0.0 without one."""
    try:
        if not torch.cuda.is_available():
            return 0.0
        return torch.cuda.get_device_properties(0).total_memory / 1e9
    except Exception:
        return 0.0


def resolve_python(config: dict, *, required: bool = True) -> Path:
    """The interpreter of the inference environment."""
    value = _section(config).get("python")
    python = Path(value).expanduser() if value else venv_python(default_venv_dir())
    if required and not python.is_file():
        raise RuntimeError(
            f"acemusic: the inference environment is missing at {python}. "
            "Create it and download the models with: "
            "sound models download acemusic --install"
        )
    return python


def resolve_build_python(config: dict) -> Path:
    """Interpreter the inference environment is built from.

    Never a conda interpreter: conda ships an older ``libstdc++`` than the CUDA
    stack was compiled against, and vLLM's flashinfer kernels then fail to load
    with ``GLIBCXX_3.4.32 not found`` — a linker error that looks nothing like
    its cause. Use the interpreter running this CLI when it is not conda's, else
    the system Python 3.12.
    """
    configured = _section(config).get("build_python")
    if configured:
        return Path(configured).expanduser()

    executable = Path(sys.executable)
    if "conda" not in str(sys.base_prefix).lower():
        return executable

    system = next(
        (Path(candidate) for candidate in SYSTEM_PYTHONS if Path(candidate).is_file()),
        None,
    )
    if system is not None:
        return system
    raise RuntimeError(
        "acemusic: this CLI runs on a conda interpreter, whose libstdc++ is too old "
        "for the CUDA stack. Point acemusic.build_python at a system Python 3.12 "
        "(for example /usr/bin/python3.12)."
    )


def resolve_lm_backend(config: dict) -> str:
    """``acemusic.lm_backend``: the program that samples the music tokens."""
    value = str(_section(config).get("lm_backend") or "vllm").strip().lower()
    if value not in LM_BACKENDS:
        raise ValueError(
            f"acemusic: unknown lm_backend '{value}' "
            f"(use {' or '.join(LM_BACKENDS)})"
        )
    return value


def resolve_precision(config: dict) -> str:
    """``acemusic.precision``: which language-model checkpoint to load.

    ``auto`` follows the card: INT4 below 12 GB (so the LM fits beside the audio
    models on an 8 GB laptop), INT8 between 12 and 22 GB, BF16 above. A machine
    without CUDA gets the BF16 checkpoint, which is the only width the portable
    Transformers baseline can run.
    """
    value = str(_section(config).get("precision", "auto")).strip().lower()
    if value in LM_FOLDERS:
        return value
    if value != "auto":
        raise ValueError(
            f"acemusic: unknown precision '{value}' "
            f"(use auto, {' or '.join(LM_FOLDERS)})"
        )

    gb = vram_gb()
    if gb == 0.0:
        return "bf16"
    if gb < 12:
        return "int4"
    if gb < 22:
        return "int8"
    return "bf16"


def resolve_lm_dir(config: dict) -> Path:
    """Directory of the language-model checkpoint this configuration loads."""
    if resolve_lm_backend(config) == "transformers":
        # The portable baseline is BF16 only; it never reads the quantized folders.
        return models_dir(config) / LM_FOLDERS["bf16"]
    return models_dir(config) / LM_FOLDERS[resolve_precision(config)]


def resolve_staged(config: dict) -> bool:
    """Whether the language model is unloaded before the audio models start.

    ``auto`` stages below 10 GB of VRAM, the project's documented 8 GB mode: one
    model set in memory at a time, at the cost of streaming overlap.
    """
    value = _section(config).get("staged", "auto")
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    if text != "auto":
        raise ValueError(
            f"acemusic: unknown staged '{value}' (use auto, true or false)"
        )
    gb = vram_gb()
    return gb == 0.0 or gb < 10.0


def required_model_dirs(config: dict) -> list[Path]:
    """The folders the generation run reads, in report order."""
    return [resolve_lm_dir(config), models_dir(config) / "dit", models_dir(config) / "decoder"]


def missing_model_dirs(config: dict) -> list[Path]:
    """Required folders that hold no checkpoint."""
    return [
        path for path in required_model_dirs(config)
        if not (path / "config.json").is_file()
    ]


def build_generate_command(
    config: dict,
    *,
    prompt: str,
    duration: float | None = None,
    lyrics: str | None = None,
    seed: int | None = None,
    python: Path | None = None,
) -> list[str]:
    """Map config + CLI values to a ``python -m acemusic.generate`` command.

    Kept free of the model runtime so it is unit-testable without the engine
    installed. ``--models`` is enough for the language model: the worker picks
    ``MODELS/lm-int4`` (or ``lm-int8``/``lm``) from ``--bits`` itself.
    """
    section = _section(config)
    python = python or resolve_python(config, required=False)
    backend = resolve_lm_backend(config)

    command = [
        str(python),
        "-m",
        "acemusic.generate",
        "--models",
        str(models_dir(config)),
        "--out",
        str(sessions_dir(config)),
        "--caption",
        prompt,
        "--lm-backend",
        backend,
    ]
    if backend != "transformers":
        # vLLM reads the width the checkpoint was written with, so --bits picks the
        # folder; the Transformers baseline runs BF16 and rejects any other width.
        command += ["--bits", str(LM_BITS[resolve_precision(config)])]

    if resolve_staged(config):
        command.append("--staged")

    command += ["--lyrics", "" if lyrics in (None, INSTRUMENTAL) else lyrics]

    if duration:
        command += ["--duration", f"{min(float(duration), MAX_DURATION):g}"]
    if seed is not None:
        command += ["--seed", str(int(seed))]

    command.append("--quiet")
    command += [str(item) for item in (section.get("extra") or [])]
    return command


def parse_result(stdout: str) -> dict[str, Any]:
    """Read the JSON line ``acemusic.generate`` prints when the song is saved.

    Model-process logs also land on stdout, so the last parseable JSON object
    carrying a ``session`` wins rather than the whole stream being parsed.
    """
    for line in reversed(stdout.strip().splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("session"):
            return payload
    raise RuntimeError(
        "acemusic: the run finished without a session result. "
        "Its logs are in the sessions directory: "
        f"{tool_dir() / 'sessions'}"
    )


def load_song(session: Path) -> tuple[np.ndarray, int]:
    """Read the generated ``music.wav`` as float32 frames."""
    import soundfile as sf

    wav = Path(session) / "music.wav"
    if not wav.is_file():
        raise RuntimeError(f"acemusic: the run did not write {wav}")

    audio, sample_rate = sf.read(str(wav), dtype="float32", always_2d=False)
    return np.ascontiguousarray(audio, dtype=np.float32), int(sample_rate)


class AcemusicPlugin(MusicGenPlugin):
    """ACE Music v1 Flash: whole songs by a looped LM, a DiT and an audio decoder.

    Runs in the project's own inference environment, never in this process:
    ``python -m acemusic.generate`` writes ``music.wav`` into a session directory
    and prints its path as JSON. The environment is isolated because ACE Music
    needs ``torch>=2.14`` and ``transformers>=5.20``; see
    ``sound models download acemusic --install``.
    """

    name = "acemusic"

    def __init__(self, config: dict):
        self.config = config

    @staticmethod
    def _log(verbose: bool, message: str) -> None:
        if verbose:
            print(f"acemusic: {message}", file=sys.stderr, flush=True)

    def generate(
        self,
        prompt: str,
        duration: float,
        lyrics: str | None = None,
        seed: int | None = None,
        verbose: bool = False,
        **kwargs: Any,
    ) -> tuple[torch.Tensor, int]:
        section = _section(self.config)
        python = resolve_python(self.config)

        missing = missing_model_dirs(self.config)
        if missing:
            names = ", ".join(str(path) for path in missing)
            raise RuntimeError(
                f"acemusic: no model found in {names}. Download it with: "
                "sound models download acemusic"
            )

        sessions = sessions_dir(self.config)
        sessions.mkdir(parents=True, exist_ok=True)

        command = build_generate_command(
            self.config,
            prompt=prompt,
            duration=duration,
            lyrics=lyrics,
            seed=seed,
            python=python,
        )
        self._log(verbose, " ".join(command))

        timeout = float(section.get("timeout", 1800) or 0) or None
        try:
            if verbose:
                # stderr is inherited so the engine's own progress reaches the terminal.
                process = subprocess.run(
                    command, stdout=subprocess.PIPE, text=True, timeout=timeout
                )
            else:
                process = subprocess.run(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                )
        except FileNotFoundError as exc:
            raise RuntimeError(f"acemusic: cannot run {python}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"acemusic: generation exceeded {timeout:g}s "
                "(raise acemusic.timeout for longer songs)"
            ) from exc

        if process.returncode != 0:
            detail = (process.stderr or "").strip().splitlines()[-20:]
            reason = "\n".join(detail) or (
                f"exit code {process.returncode}; its logs went to the terminal. "
                f"Session files: {sessions}"
            )
            raise RuntimeError(f"acemusic: generation failed\n{reason}")

        payload = parse_result(process.stdout or "")
        session = Path(payload["session"])
        audio, sample_rate = load_song(session)

        self._log(
            verbose,
            f"saved {session} ({payload.get('music_tokens', 0)} music tokens, "
            f"{payload.get('samples', len(audio))} samples)",
        )

        if not section.get("keep_sessions", True):
            shutil.rmtree(session, ignore_errors=True)

        return torch.from_numpy(audio), sample_rate
