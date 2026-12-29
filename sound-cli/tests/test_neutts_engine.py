from __future__ import annotations

import sys
import types
from pathlib import Path

import numpy as np
import pytest
import torch

from core.config import get_default_config
from plugins.neutts.plugin import (
    NeuTTSPlugin,
    resolve_neutts_language,
)


class FakeNeuTTSMini:
    instances: list["FakeNeuTTSMini"] = []

    def __init__(self, **kwargs):
        self.init_kwargs = kwargs
        self.sample_rate = 24000
        self.infer_calls: list[dict] = []
        self.voice_calls: list[dict] = []
        FakeNeuTTSMini.instances.append(self)

    def infer(self, text, speaker=None, language=None):
        self.infer_calls.append({"text": text, "speaker": speaker, "language": language})
        return np.full(2400, 0.25, dtype=np.float32)

    def add_voice(self, name, audio, transcript, language=None, save_as=None):
        self.voice_calls.append(
            {
                "name": name,
                "audio": audio,
                "transcript": transcript,
                "language": language,
                "save_as": save_as,
            }
        )
        if save_as is not None:
            Path(save_as).write_bytes(b"encoded voice")


@pytest.fixture
def fake_neutts(monkeypatch, tmp_path):
    FakeNeuTTSMini.instances = []
    module = types.ModuleType("neutts")
    module.NeuTTSMini = FakeNeuTTSMini
    monkeypatch.setitem(sys.modules, "neutts", module)
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(
        "plugins.neutts.plugin.get_tool_cache_dir",
        lambda tool: cache_dir,
    )
    return FakeNeuTTSMini, cache_dir


class TestNeuTTSLanguage:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, "en"),
            ("en", "en"),
            ("EN-us", "en"),
            ("en-GB", "en-gb"),
            ("British English", "en-gb"),
            ("French", "fr"),
            ("fr-FR", "fr"),
            ("pt-br", "pt"),
            ("zh-CN", "zh"),
            ("ja_JP", "ja"),
            ("ko", "ko"),
        ],
    )
    def test_language_resolution(self, value, expected):
        assert resolve_neutts_language(value) == expected

    def test_unsupported_language_fails_loudly(self):
        with pytest.raises(ValueError, match="Unsupported language"):
            resolve_neutts_language("tlh")


class TestNeuTTSPlugin:
    def test_is_default_with_safe_config(self):
        defaults = get_default_config()
        assert defaults["default_engine"] == "neutts"
        cfg = defaults["neutts"]
        assert cfg["model"] == "neuphonic/neutts-mini-1"
        assert cfg["language"] == "en"
        assert cfg["voice"] is None
        assert cfg["telemetry"] is False

    def test_manifest_discovers_tts_engine(self):
        from common.core.registry import discover_plugins
        from plugins.base import TTSPlugin

        tool_root = Path(__file__).resolve().parents[1]
        manifests = discover_plugins({}, tool_root=tool_root)
        assert "neutts" in manifests
        assert issubclass(manifests["neutts"].engine_class, TTSPlugin)

    def test_synthesize_returns_tensor_and_uses_language_and_voice(self, fake_neutts):
        fake_cls, _ = fake_neutts
        plugin = NeuTTSPlugin({"neutts": {"telemetry": False}})
        audio, sr = plugin.synthesize(
            "Bonjour",
            voice="camille",
            speed=99.0,
            language="French",
        )

        assert isinstance(audio, torch.Tensor)
        assert audio.dtype == torch.float32
        assert audio.shape == (2400,)
        assert sr == 24000
        engine = fake_cls.instances[0]
        assert engine.init_kwargs["telemetry"] is False
        assert engine.init_kwargs["language"] == "en"
        assert engine.infer_calls == [
            {"text": "Bonjour", "speaker": "camille", "language": "fr"}
        ]

        plugin.synthesize("Encore", voice="", speed=1.0, language="fr")
        assert len(fake_cls.instances) == 1
        assert engine.infer_calls[-1] == {
            "text": "Encore",
            "speaker": None,
            "language": "fr",
        }

    def test_telemetry_can_be_enabled(self, fake_neutts):
        fake_cls, _ = fake_neutts
        plugin = NeuTTSPlugin({"neutts": {"telemetry": True}})
        plugin.synthesize("Hello", voice=None, speed=1.0, language="en")
        assert fake_cls.instances[0].init_kwargs["telemetry"] is True

    def test_clone_requires_transcript_before_loading_model(self, fake_neutts, tmp_path):
        fake_cls, _ = fake_neutts
        clip = tmp_path / "voice.wav"
        clip.write_bytes(b"audio")
        plugin = NeuTTSPlugin({"neutts": {}})

        with pytest.raises(ValueError, match="exact transcript"):
            plugin.synthesize(
                "Hello",
                voice=None,
                speed=1.0,
                language="en",
                clone=str(clip),
                ref_text=None,
            )
        assert fake_cls.instances == []

    def test_clone_fails_clearly_for_missing_recording(self, fake_neutts, tmp_path):
        fake_cls, _ = fake_neutts
        plugin = NeuTTSPlugin({"neutts": {}})
        with pytest.raises(FileNotFoundError, match="clone recording not found"):
            plugin.synthesize(
                "Hello",
                voice=None,
                speed=1.0,
                language="en",
                clone=str(tmp_path / "missing.wav"),
                ref_text="Hello",
            )
        assert fake_cls.instances == []

    def test_clone_is_encoded_once_and_reused_from_cache(self, fake_neutts, tmp_path):
        fake_cls, cache_dir = fake_neutts
        clip = tmp_path / "voice.wav"
        clip.write_bytes(b"audio bytes")

        first = NeuTTSPlugin({"neutts": {}})
        first.synthesize(
            "Hello",
            voice=None,
            speed=1.0,
            language="en",
            clone=str(clip),
            ref_text="The reference sentence.",
        )
        engine1 = fake_cls.instances[0]
        assert engine1.voice_calls[0]["audio"] == clip
        assert engine1.voice_calls[0]["save_as"] is not None
        assert engine1.infer_calls[0]["speaker"].startswith("sound_clone_")

        cache_files = list((cache_dir / "neutts").glob("*.mtv"))
        assert len(cache_files) == 1
        assert not list((cache_dir / "neutts").glob(".*.mtv"))

        second = NeuTTSPlugin({"neutts": {}})
        second.synthesize(
            "Hello again",
            voice=None,
            speed=1.0,
            language="en",
            clone=str(clip),
            ref_text="The reference sentence.",
        )
        engine2 = fake_cls.instances[1]
        assert engine2.voice_calls[0]["audio"] == cache_files[0]
        assert engine2.voice_calls[0]["save_as"] is None

        third = NeuTTSPlugin({"neutts": {}})
        third.synthesize(
            "Different recording language",
            voice=None,
            speed=1.0,
            language="fr",
            clone=str(clip),
            ref_text="The reference sentence.",
        )
        assert len(list((cache_dir / "neutts").glob("*.mtv"))) == 2

    def test_rejects_non_finite_model_audio(self, fake_neutts):
        fake_cls, _ = fake_neutts

        def bad_infer(self, text, speaker=None, language=None):
            return np.array([np.nan], dtype=np.float32)

        fake_cls.infer = bad_infer
        plugin = NeuTTSPlugin({"neutts": {}})
        with pytest.raises(RuntimeError, match="non-finite"):
            plugin.synthesize("Hello", voice=None, speed=1.0, language="en")
