from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import torch

from common.core.paths import get_tool_cache_dir
from plugins.base import TTSPlugin

_NEUTTS_LANGS = frozenset({"en", "en-gb", "fr", "de", "es", "pt", "it", "ko", "zh", "ja"})

_NEUTTS_LANG_ALIASES: dict[str, str] = {
    "english": "en",
    "american english": "en",
    "british english": "en-gb",
    "french": "fr",
    "german": "de",
    "spanish": "es",
    "portuguese": "pt",
    "italian": "it",
    "korean": "ko",
    "chinese": "zh",
    "mandarin chinese": "zh",
    "japanese": "ja",
}

_CLONE_CACHE_SUBDIR = "neutts"


def resolve_neutts_language(language: str | None) -> str:
    """Normalise a language value to a NeuTTS Mini 1 language code.

    Accepts ISO 639-1 shorthands, regional tags (``en-GB``, ``fr-FR``,
    ``pt-BR``, ``zh-CN``), and human-readable names. Regional variants other
    than British English use the base language; NeuTTS only has a distinct
    reading convention for ``en-GB``.

    Raises ``ValueError`` on unsupported languages rather than silently
    producing mispronounced audio.
    """
    if not language:
        return "en"
    key = language.strip().lower().replace("_", "-")
    if key in _NEUTTS_LANGS:
        return key
    if key in _NEUTTS_LANG_ALIASES:
        return _NEUTTS_LANG_ALIASES[key]
    base = key.split("-", 1)[0]
    if base in _NEUTTS_LANGS:
        return base
    msg = (
        f"Unsupported language {language!r} for neutts engine. "
        f"Supported languages: {', '.join(sorted(_NEUTTS_LANGS))}"
    )
    raise ValueError(msg)


class NeuTTSPlugin(TTSPlugin):
    """TTS engine using NeuTTS Mini 1 (CPU, streaming-capable, voice cloning).

    NeuTTS has no speed parameter; ``speed`` is accepted for interface
    compatibility and ignored. The global ``--accelerate`` post-processing
    still applies. Anonymous telemetry is disabled unless ``telemetry: true``
    is set in the engine config.
    """

    name = "neutts"

    def __init__(self, config: dict):
        self.config = config.get(self.name) if isinstance(config.get(self.name), dict) else config
        self._engine: Any = None

    def _get_engine(self):
        if self._engine is not None:
            return self._engine

        try:
            from neutts import NeuTTSMini
        except ImportError as exc:
            msg = (
                "The neutts package is required for the default NeuTTS engine. "
                "Install it with: pip install 'neutts>=2.0.1,<3.0.0'"
            )
            raise RuntimeError(msg) from exc

        try:
            self._engine = NeuTTSMini(
                backbone_repo=self.config.get("model", "neuphonic/neutts-mini-1"),
                language=resolve_neutts_language(self.config.get("language", "en")),
                seed=self.config.get("seed"),
                n_threads=int(self.config.get("n_threads", 0)),
                telemetry=bool(self.config.get("telemetry", False)),
                revision=self.config.get("revision"),
            )
        except Exception as exc:
            msg = (
                f"Could not load NeuTTS Mini 1: {exc}\n"
                "On first use, accept the model terms at "
                "https://huggingface.co/neuphonic/neutts-mini-1 and authenticate with "
                "'hf auth login' (or set HF_TOKEN)."
            )
            raise RuntimeError(msg) from exc
        return self._engine

    def _register_clone(
        self,
        engine,
        clone: str | Path,
        ref_text: str,
        language: str,
    ) -> str:
        clone_path = Path(clone).expanduser()
        if not clone_path.is_file():
            msg = f"NeuTTS voice clone recording not found: {clone_path}"
            raise FileNotFoundError(msg)

        model_repo = str(self.config.get("model", "neuphonic/neutts-mini-1"))
        digest = hashlib.sha256()
        for part in (
            model_repo.encode("utf-8"),
            language.encode("utf-8"),
            ref_text.encode("utf-8"),
            clone_path.read_bytes(),
        ):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
        cache_key = digest.hexdigest()[:24]
        name = f"sound_clone_{cache_key}"
        cache_dir = get_tool_cache_dir("sound") / _CLONE_CACHE_SUBDIR
        cache_path = cache_dir / f"{cache_key}.mtv"

        if cache_path.is_file():
            engine.add_voice(
                name,
                cache_path,
                ref_text,
                language=language,
            )
            return name

        cache_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{cache_key}.", suffix=".mtv", dir=cache_dir)
        os.close(fd)
        tmp_path = Path(tmp_name)
        tmp_path.unlink(missing_ok=True)
        try:
            engine.add_voice(
                name,
                clone_path,
                ref_text,
                language=language,
                save_as=tmp_path,
            )
            os.replace(tmp_path, cache_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        return name

    def synthesize(
        self,
        text: str,
        voice: str | None,
        speed: float,
        **kwargs,
    ) -> tuple[torch.Tensor, int]:
        language = resolve_neutts_language(kwargs.get("language"))
        clone = kwargs.get("clone")
        ref_text = kwargs.get("ref_text")

        if clone and not (ref_text and str(ref_text).strip()):
            msg = (
                "NeuTTS voice cloning needs both the recording (--clone / clone) and "
                "its exact transcript (--ref-text / ref_text)."
            )
            raise ValueError(msg)

        if clone and not Path(clone).expanduser().is_file():
            msg = f"NeuTTS voice clone recording not found: {Path(clone).expanduser()}"
            raise FileNotFoundError(msg)

        engine = self._get_engine()
        speaker = voice.strip() if isinstance(voice, str) and voice.strip() else None

        if clone:
            speaker = self._register_clone(
                engine,
                clone,
                str(ref_text).strip(),
                language,
            )

        samples = engine.infer(text, speaker=speaker, language=language)
        audio = np.asarray(samples, dtype=np.float32)
        if audio.ndim != 1 or audio.size == 0:
            msg = f"NeuTTS returned invalid audio with shape {audio.shape}"
            raise RuntimeError(msg)
        if not np.isfinite(audio).all():
            msg = "NeuTTS returned non-finite audio samples"
            raise RuntimeError(msg)

        tensor = torch.from_numpy(np.ascontiguousarray(audio).copy())
        return tensor, int(engine.sample_rate)
