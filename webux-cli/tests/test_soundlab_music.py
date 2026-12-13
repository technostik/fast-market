"""Sound Lab music: command shape, result parsing and the background job API."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from webux.soundlab import music, plugin


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(plugin.router, prefix="/api/soundlab")
    return TestClient(app)


def _fake_sound(tmp_path: Path) -> Path:
    """A stand-in for the `sound` CLI: help, models status, and a music run."""
    script = tmp_path / "fake-sound"
    script.write_text(
        """#!/usr/bin/env python3
import json, os, sys, wave

args = sys.argv[1:]
if "--help" in args:
    print("-e, --engine [acemusic|acestep|musicgen]")
    sys.exit(0)
if "status" in args:
    print(json.dumps({"python": "fake", "folders": {"lm-int4": 1}}))
    sys.exit(0)

out = args[args.index("--output") + 1]
os.makedirs(os.path.dirname(out), exist_ok=True)
with wave.open(out, "wb") as handle:
    handle.setnchannels(2)
    handle.setsampwidth(2)
    handle.setframerate(48000)
    handle.writeframes(b"\\x00\\x00" * 2 * 4800)
print("loading models")
print("rendering 4800 frames")
print(json.dumps({"path": out, "engine": "acemusic", "duration_secs": 0.1, "sample_rate": 48000}))
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _patch(monkeypatch, tmp_path: Path) -> Path:
    script = _fake_sound(tmp_path)
    monkeypatch.setattr(plugin, "_sound", lambda: str(script))
    monkeypatch.setattr(plugin, "_workdir", lambda: tmp_path)
    monkeypatch.setattr(plugin, "resolve_profile", lambda: "test")
    music.MUSIC_JOBS.clear()
    plugin._ACE_DETAIL.update(ts=0.0, data=None)
    return script


def _wait(client: TestClient, job_id: str, tries: int = 200) -> dict:
    status: dict = {}
    for _ in range(tries):
        status = client.get(f"/api/soundlab/music/status/{job_id}").json()
        if status.get("status") != "running":
            return status
        time.sleep(0.02)
    return status


class TestCommand:
    def test_required_flags(self):
        argv = music.build_music_argv(
            "/usr/bin/sound",
            prompt="jazz trio",
            engine="acemusic",
            output=Path("/out/song.wav"),
            duration=30,
            seed=7,
        )
        assert argv[:3] == ["/usr/bin/sound", "--verbose", "music"]
        assert argv[3] == "jazz trio"
        assert argv[argv.index("--engine") + 1] == "acemusic"
        assert argv[argv.index("--format") + 1] == "json"
        assert argv[argv.index("--output") + 1] == "/out/song.wav"
        assert argv[argv.index("--duration") + 1] == "30"
        assert argv[argv.index("--seed") + 1] == "7"
        assert "--instrumental" in argv

    def test_lyrics_travel_as_a_file(self):
        argv = music.build_music_argv(
            "sound",
            prompt="pop",
            engine="acestep",
            output=Path("/out/song.wav"),
            lyrics_path=Path("/out/lyrics.txt"),
            verbose=False,
        )
        assert argv[0] == "sound"
        assert argv[argv.index("--lyrics-file") + 1] == "/out/lyrics.txt"
        assert "--instrumental" not in argv

    def test_duration_is_optional(self):
        argv = music.build_music_argv("s", prompt="x", engine="musicgen", output=Path("/o.wav"))
        assert "--duration" not in argv


class TestParsing:
    def test_result_after_progress_lines(self):
        stdout = "\n".join(
            [
                "loading models",
                "rendering",
                json.dumps({"path": "/tmp/song.wav", "duration_secs": 30.0}),
            ]
        )
        assert music.parse_result(stdout)["path"] == "/tmp/song.wav"

    def test_missing_result_fails_loudly(self):
        try:
            music.parse_result("all logs, no json")
        except RuntimeError as exc:
            assert "without a JSON result" in str(exc)
        else:
            raise AssertionError("parse_result should have raised")

    def test_empty_output_fails_loudly(self):
        try:
            music.parse_result("")
        except RuntimeError as exc:
            assert "no result" in str(exc)
        else:
            raise AssertionError("parse_result should have raised")


class TestBudget:
    def test_acemusic_estimate_tracks_song_length(self):
        assert music.estimate_seconds("acemusic", 30) == 240

    def test_other_engines_are_not_guessed(self):
        assert music.estimate_seconds("acestep", 30) is None

    def test_timeout_scales_for_long_songs(self):
        assert music.timeout_for("acestep", 30) == 900
        assert music.timeout_for("acemusic", 600) == 12600


class TestApi:
    def test_music_engines_are_parsed_from_the_cli(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        with _client() as client:
            payload = client.get("/api/soundlab/music/engines").json()
        assert payload["engines"] == ["acemusic", "acestep", "musicgen"]
        assert payload["default"] == "acestep" or isinstance(payload["default"], str)
        assert "acemusic" in payload

    def test_acemusic_detail_is_the_models_status_report(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        with _client() as client:
            payload = client.get("/api/soundlab/music/acemusic").json()
        assert payload["python"] == "fake"

    def test_job_runs_in_the_background_and_reports_the_song(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        with _client() as client:
            response = client.post(
                "/api/soundlab/music",
                json={"engine": "acemusic", "prompt": "jazz trio", "duration": 5},
            )
            assert response.status_code == 200, response.text
            job_id = response.json()["job_id"]

            status = _wait(client, job_id)
            assert status["status"] == "done", status
            assert status["sample_rate"] == 48000
            assert status["duration_seconds"] == 0.1
            assert Path(status["output"]).is_file()
            assert "loading models" in status["log"]
            assert status["output"].endswith(".wav")

            recent = client.get("/api/soundlab/music/recent").json()["jobs"]
            assert recent[0]["job_id"] == job_id

    def test_lyrics_are_written_into_the_workdir(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        with _client() as client:
            response = client.post(
                "/api/soundlab/music",
                json={
                    "engine": "acestep",
                    "prompt": "pop",
                    "duration": 5,
                    "instrumental": False,
                    "lyrics": "[Verse]\nhello",
                },
            )
            assert response.status_code == 200, response.text
            _wait(client, response.json()["job_id"])
        lyrics = list((tmp_path / "soundlab").glob("lyrics_*.txt"))
        assert lyrics and lyrics[0].read_text(encoding="utf-8") == "[Verse]\nhello"

    def test_instrumental_does_not_write_lyrics(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        with _client() as client:
            response = client.post(
                "/api/soundlab/music",
                json={"engine": "acemusic", "prompt": "lofi", "duration": 5, "instrumental": True},
            )
            job_id = response.json()["job_id"]
            _wait(client, job_id)
        assert not list((tmp_path / "soundlab").glob("lyrics_*.txt"))

    def test_empty_prompt_is_rejected(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        with _client() as client:
            response = client.post(
                "/api/soundlab/music", json={"engine": "acemusic", "prompt": "  "}
            )
        assert response.status_code == 400

    def test_duration_is_bounded(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        with _client() as client:
            response = client.post(
                "/api/soundlab/music",
                json={"engine": "acemusic", "prompt": "x", "duration": 900},
            )
        assert response.status_code == 400

    def test_one_job_at_a_time(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        music.MUSIC_JOBS["running"] = music.MusicJob(
            job_id="running",
            engine="acemusic",
            prompt="already running",
            duration=30,
            seed=None,
            instrumental=True,
            output=str(tmp_path / "a.wav"),
            timeout=900,
            eta_seconds=240,
        )
        with _client() as client:
            response = client.post(
                "/api/soundlab/music", json={"engine": "acemusic", "prompt": "jazz"}
            )
        assert response.status_code == 409
        assert plugin._is_busy() is True

    def test_unknown_job_is_terminal(self, tmp_path, monkeypatch):
        _patch(monkeypatch, tmp_path)
        with _client() as client:
            payload = client.get("/api/soundlab/music/status/nope").json()
        assert payload["status"] == "done"
        assert payload["gone"] is True


class TestReadiness:
    def test_missing_everything_is_reported(self, tmp_path):
        info = plugin._acemusic_readiness(
            {"acemusic": {"python": str(tmp_path / "nope"), "models": str(tmp_path / "models")}}
        )
        assert info["ready"] is False
        assert info["missing"] == [
            "inference environment",
            "language model",
            "dit weights",
            "decoder weights",
        ]
        assert info["command"] == "sound models download acemusic --install"

    def test_complete_install_is_ready(self, tmp_path):
        python = tmp_path / "python"
        python.write_text("", encoding="utf-8")
        for folder in ("lm-int4", "dit", "decoder"):
            (tmp_path / "models" / folder).mkdir(parents=True)
            (tmp_path / "models" / folder / "config.json").write_text("{}", encoding="utf-8")
        info = plugin._acemusic_readiness(
            {"acemusic": {"python": str(python), "models": str(tmp_path / "models")}}
        )
        assert info["ready"] is True
        assert info["missing"] == []
