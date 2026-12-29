"""Sound Lab TTS: request fields forwarded to the `sound speak` CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from webux.soundlab import plugin


def _fake_sound(tmp_path: Path) -> Path:
    script = tmp_path / "fake-sound"
    script.write_text(
        """#!/usr/bin/env python3
import json, os, sys, wave

args = sys.argv[1:]
with open(os.environ["SOUNDLAB_CAPTURE"], "w", encoding="utf-8") as handle:
    json.dump(args, handle)
out = args[args.index("--output") + 1]
os.makedirs(os.path.dirname(out), exist_ok=True)
with wave.open(out, "wb") as handle:
    handle.setnchannels(1)
    handle.setsampwidth(2)
    handle.setframerate(24000)
    handle.writeframes(b"\\x00\\x00" * 2400)
print(json.dumps({"path": out, "engine": "neutts", "duration_secs": 0.1, "sample_rate": 24000}))
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_generate_forwards_clone_and_transcript(monkeypatch, tmp_path):
    script = _fake_sound(tmp_path)
    capture = tmp_path / "args.json"
    clip = tmp_path / "voice.wav"
    clip.write_bytes(b"recording")
    monkeypatch.setattr(plugin, "_sound", lambda: str(script))
    monkeypatch.setattr(plugin, "_workdir", lambda: tmp_path)
    monkeypatch.setattr(plugin, "_sound_config", lambda: {"default_engine": "neutts"})
    monkeypatch.setenv("SOUNDLAB_CAPTURE", str(capture))
    plugin._jobs.clear()
    plugin._LOGS.clear()

    app = FastAPI()
    app.include_router(plugin.router, prefix="/api/soundlab")
    client = TestClient(app)

    transcript = "Aujourd’hui, je veux vous parler d’une vérité simple."
    response = client.post(
        "/api/soundlab/generate",
        json={
            "engine": "neutts",
            "text": "Bonjour",
            "voice": "camille",
            "language": "fr",
            "accelerate": 1.2,
            "clone": str(clip),
            "ref_text": transcript,
        },
    )
    assert response.status_code == 200, response.text

    args = json.loads(capture.read_text(encoding="utf-8"))
    assert args[0] == "speak"
    assert args[args.index("--engine") + 1] == "neutts"
    assert args[args.index("--voice") + 1] == "camille"
    assert args[args.index("--language") + 1] == "fr"
    assert args[args.index("--accelerate") + 1] == "1.2"
    assert args[args.index("--clone") + 1] == str(clip.resolve())
    assert args[args.index("--ref-text") + 1] == transcript
