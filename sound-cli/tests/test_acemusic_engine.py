from __future__ import annotations

import importlib
import json
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
import torch

from commands.models.acemusic import download_folders
from plugins.acemusic import plugin as ac


def _config(**section) -> dict:
    return {"acemusic": section}


def _models_tree(root: Path, precision: str = "int4") -> Path:
    """A models directory holding the folders a run reads."""
    for folder in (ac.LM_FOLDERS[precision], "dit", "decoder"):
        directory = root / folder
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "config.json").write_text("{}", encoding="utf-8")
    return root


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _session(tmp_path: Path, frames: int = 4800, channels: int = 2) -> Path:
    session = tmp_path / "sessions" / "session-1"
    session.mkdir(parents=True, exist_ok=True)
    audio = np.zeros((frames, channels), dtype=np.float32)
    sf.write(str(session / "music.wav"), audio, ac.SAMPLE_RATE)
    return session


class TestResolvePrecision:
    def test_small_card_gets_int4(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        assert ac.resolve_precision({}) == "int4"

    def test_mid_card_gets_int8(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 16.0)
        assert ac.resolve_precision({}) == "int8"

    def test_large_card_gets_bf16(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 24.0)
        assert ac.resolve_precision({}) == "bf16"

    def test_no_gpu_gets_bf16(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 0.0)
        assert ac.resolve_precision({}) == "bf16"

    def test_explicit_precision_wins(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        assert ac.resolve_precision(_config(precision="bf16")) == "bf16"

    def test_unknown_precision_fails_loudly(self):
        with pytest.raises(ValueError, match="unknown precision"):
            ac.resolve_precision(_config(precision="fp8"))


class TestResolveBuildPython:
    def test_explicit_override_wins(self, tmp_path):
        assert ac.resolve_build_python(_config(build_python=str(tmp_path))) == tmp_path

    def test_uses_the_running_interpreter_outside_conda(self, monkeypatch):
        monkeypatch.setattr(ac.sys, "executable", "/opt/py/bin/python3.12")
        monkeypatch.setattr(ac.sys, "base_prefix", "/opt/py")
        assert ac.resolve_build_python({}) == Path("/opt/py/bin/python3.12")

    def test_conda_falls_back_to_the_system_python(self, monkeypatch):
        monkeypatch.setattr(ac.sys, "executable", "/home/x/miniconda3/bin/python")
        monkeypatch.setattr(ac.sys, "base_prefix", "/home/x/miniconda3")
        monkeypatch.setattr(ac, "SYSTEM_PYTHONS", (str(Path(__file__)),))
        assert ac.resolve_build_python({}) == Path(__file__)

    def test_conda_without_a_system_python_fails_loudly(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ac.sys, "base_prefix", "/home/x/miniconda3")
        monkeypatch.setattr(ac, "SYSTEM_PYTHONS", (str(tmp_path / "nope"),))
        with pytest.raises(RuntimeError, match="libstdc\\+\\+"):
            ac.resolve_build_python({})


class TestResolveStaged:
    def test_staged_below_ten_gigabytes(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        assert ac.resolve_staged({}) is True

    def test_streaming_above_ten_gigabytes(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 24.0)
        assert ac.resolve_staged({}) is False

    def test_cpu_stages(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 0.0)
        assert ac.resolve_staged({}) is True

    def test_explicit_values(self):
        assert ac.resolve_staged(_config(staged=False)) is False
        assert ac.resolve_staged(_config(staged="true")) is True
        assert ac.resolve_staged(_config(staged="off")) is False

    def test_unknown_value_fails_loudly(self):
        with pytest.raises(ValueError, match="unknown staged"):
            ac.resolve_staged(_config(staged="maybe"))


class TestLmDirectory:
    def test_vllm_uses_the_quantized_folder(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        config = _config(models="/models")
        assert ac.resolve_lm_dir(config) == Path("/models/lm-int4")

    def test_transformers_uses_the_bf16_folder(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        config = _config(models="/models", lm_backend="transformers")
        assert ac.resolve_lm_dir(config) == Path("/models/lm")

    def test_nanovllm_follows_the_precision(self):
        config = _config(models="/models", lm_backend="nanovllm", precision="int8")
        assert ac.resolve_lm_dir(config) == Path("/models/lm-int8")

    def test_unknown_backend_fails_loudly(self):
        with pytest.raises(ValueError, match="unknown lm_backend"):
            ac.resolve_lm_dir(_config(lm_backend="mlx"))


class TestBuildGenerateCommand:
    python = Path("/venv/bin/python")

    def _command(self, monkeypatch, **kwargs):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        config = _config(models="/models", sessions="/sessions")
        return ac.build_generate_command(
            config, python=self.python, **kwargs
        )

    def test_core_flags(self, monkeypatch):
        command = self._command(monkeypatch, prompt="jazz trio", duration=30)
        assert command[:3] == [str(self.python), "-m", "acemusic.generate"]
        assert command[command.index("--models") + 1] == "/models"
        assert command[command.index("--out") + 1] == "/sessions"
        assert command[command.index("--caption") + 1] == "jazz trio"
        assert command[command.index("--duration") + 1] == "30"
        assert command[command.index("--lm-backend") + 1] == "vllm"
        assert command[command.index("--bits") + 1] == "4"
        assert "--staged" in command
        assert "--quiet" in command

    def test_lyrics_default_to_instrumental(self, monkeypatch):
        command = self._command(monkeypatch, prompt="jazz")
        assert command[command.index("--lyrics") + 1] == ""

    def test_instrumental_tag_is_not_a_lyric(self, monkeypatch):
        command = self._command(monkeypatch, prompt="jazz", lyrics=ac.INSTRUMENTAL)
        assert command[command.index("--lyrics") + 1] == ""

    def test_lyrics_are_passed_through(self, monkeypatch):
        command = self._command(monkeypatch, prompt="pop", lyrics="[Verse]\nhi")
        assert command[command.index("--lyrics") + 1] == "[Verse]\nhi"

    def test_seed_is_passed(self, monkeypatch):
        command = self._command(monkeypatch, prompt="pop", seed=7)
        assert command[command.index("--seed") + 1] == "7"

    def test_duration_is_capped_at_ten_minutes(self, monkeypatch):
        command = self._command(monkeypatch, prompt="pop", duration=900)
        assert command[command.index("--duration") + 1] == "600"

    def test_transformers_takes_no_bits_flag(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        config = _config(models="/models", lm_backend="transformers")
        command = ac.build_generate_command(config, prompt="pop", python=self.python)
        assert "--bits" not in command
        assert command[command.index("--lm-backend") + 1] == "transformers"

    def test_extra_flags_are_appended(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 24.0)
        config = _config(models="/models", extra=["--abc"])
        command = ac.build_generate_command(config, prompt="pop", python=self.python)
        assert command[-1] == "--abc"
        assert "--staged" not in command


class TestParseResult:
    def test_reads_the_session_line(self):
        stdout = "\n".join(
            [
                "some log line",
                json.dumps({"session": "/tmp/s1", "music_tokens": 12, "samples": 4800}),
            ]
        )
        assert ac.parse_result(stdout)["session"] == "/tmp/s1"

    def test_ignores_json_without_a_session(self):
        stdout = json.dumps({"music_tokens": 3})
        with pytest.raises(RuntimeError, match="without a session result"):
            ac.parse_result(stdout)

    def test_empty_output_fails_loudly(self):
        with pytest.raises(RuntimeError, match="without a session result"):
            ac.parse_result("")


class TestGenerate:
    def _plugin(self, tmp_path: Path, **section) -> ac.AcemusicPlugin:
        models = _models_tree(tmp_path / "models")
        python = tmp_path / "python"
        python.write_text("#!/bin/sh\n", encoding="utf-8")
        python.chmod(0o755)
        config = _config(
            models=str(models),
            sessions=str(tmp_path / "sessions"),
            python=str(python),
            **section,
        )
        return ac.AcemusicPlugin(config)

    def test_returns_the_generated_audio(self, tmp_path, monkeypatch):
        plugin = self._plugin(tmp_path)
        session = _session(tmp_path)
        payload = json.dumps({"session": str(session), "samples": 4800, "music_tokens": 3})
        monkeypatch.setattr(
            ac.subprocess, "run", lambda *a, **k: _Proc(0, payload + "\n")
        )

        audio, sample_rate = plugin.generate("jazz trio", duration=30.0)

        assert sample_rate == ac.SAMPLE_RATE
        assert tuple(audio.shape) == (4800, 2)
        assert audio.dtype == torch.float32

    def test_sessions_are_removed_when_asked(self, tmp_path, monkeypatch):
        plugin = self._plugin(tmp_path, keep_sessions=False)
        session = _session(tmp_path)
        payload = json.dumps({"session": str(session)})
        monkeypatch.setattr(
            ac.subprocess, "run", lambda *a, **k: _Proc(0, payload + "\n")
        )

        plugin.generate("jazz trio", duration=30.0)

        assert not session.exists()

    def test_missing_models_name_the_download_command(self, tmp_path):
        python = tmp_path / "python"
        python.write_text("#!/bin/sh\n", encoding="utf-8")
        plugin = ac.AcemusicPlugin(
            _config(models=str(tmp_path / "empty"), python=str(python))
        )
        with pytest.raises(RuntimeError, match="sound models download acemusic"):
            plugin.generate("jazz trio", duration=30.0)

    def test_missing_environment_names_the_install_command(self, tmp_path):
        plugin = ac.AcemusicPlugin(_config(python=str(tmp_path / "nope")))
        with pytest.raises(RuntimeError, match="sound models download acemusic --install"):
            plugin.generate("jazz trio", duration=30.0)

    def test_failed_generation_reports_the_reason(self, tmp_path, monkeypatch):
        plugin = self._plugin(tmp_path)
        monkeypatch.setattr(
            ac.subprocess,
            "run",
            lambda *a, **k: _Proc(1, "", "CUDA out of memory\nmore detail"),
        )
        with pytest.raises(RuntimeError, match="CUDA out of memory"):
            plugin.generate("jazz trio", duration=30.0)

    def test_verbose_failure_points_at_the_sessions_dir(self, tmp_path, monkeypatch):
        plugin = self._plugin(tmp_path)
        monkeypatch.setattr(ac.subprocess, "run", lambda *a, **k: _Proc(1, "", ""))
        with pytest.raises(RuntimeError, match="Session files"):
            plugin.generate("jazz trio", duration=30.0, verbose=True)

    def test_timeout_is_reported(self, tmp_path, monkeypatch):
        plugin = self._plugin(tmp_path, timeout=5)

        def boom(*args, **kwargs):
            raise ac.subprocess.TimeoutExpired(cmd="x", timeout=5)

        monkeypatch.setattr(ac.subprocess, "run", boom)
        with pytest.raises(RuntimeError, match="exceeded"):
            plugin.generate("jazz trio", duration=30.0)


class TestDownloadPlan:
    def test_int4_plan(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        assert download_folders({}) == ["lm-int4", "dit", "decoder"]

    def test_drafter_is_optional(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        assert download_folders({}, with_drafter=True)[-1] == "drafter"

    def test_transformers_plan_is_bf16(self, monkeypatch):
        monkeypatch.setattr(ac, "vram_gb", lambda: 8.0)
        folders = download_folders(_config(lm_backend="transformers"))
        assert folders == ["lm", "dit", "decoder"]


class TestManifest:
    def test_declares_a_music_engine(self):
        from plugins.acemusic.register import register
        from plugins.base import MusicGenPlugin

        manifest = register({})
        assert manifest.name == "acemusic"
        assert issubclass(manifest.engine_class, MusicGenPlugin)


class TestCommands:
    def test_music_help_lists_the_engine(self, runner):
        import cli.main as cli_mod

        importlib.reload(cli_mod)
        result = runner.invoke(cli_mod.main, ["music", "--help"])
        assert result.exit_code == 0
        assert "acemusic" in result.output

    def test_models_help_lists_the_subcommands(self, runner):
        import cli.main as cli_mod

        importlib.reload(cli_mod)
        result = runner.invoke(cli_mod.main, ["models", "--help"])
        assert result.exit_code == 0
        assert "download" in result.output
        assert "status" in result.output
