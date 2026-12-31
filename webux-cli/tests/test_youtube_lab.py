"""YouTube Lab: URL parsing, output formatting, API guards and fallback pipeline."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from webux.youtube_lab import pipeline, plugin


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(plugin.router, prefix="/api/youtube_lab")
    return TestClient(app)


# ── URL parsing ──────────────────────────────────────────────────────────────


def test_parse_input_watch_shorts_youtu_be_and_dedupe():
    text = """
    https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10s
    https://youtube.com/shorts/abcdefghijk
    https://youtu.be/dQw4w9WgXcQ
    https://www.youtube.com/live/liveid12345
    """
    items = pipeline.parse_input(text)
    assert [(i.video_id, i.status) for i in items] == [
        ("dQw4w9WgXcQ", "pending"),
        ("abcdefghijk", "pending"),
        ("dQw4w9WgXcQ", "skipped"),
        ("liveid12345", "pending"),
    ]
    assert items[0].url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert "Duplicate of" in items[2].error


def test_parse_input_reports_invalid_lines():
    items = pipeline.parse_input("not a link\n\nhttps://www.youtube.com/shorts/abcdefghijk")
    assert len(items) == 2
    assert items[0].status == "error"
    assert items[0].video_id == ""
    assert items[1].status == "pending"


def test_parse_input_ignores_other_urls_inside_line():
    items = pipeline.parse_input(
        "watch https://www.youtube.com/watch?v=dQw4w9WgXcQ & https://example.com"
    )
    assert len(items) == 1
    assert items[0].video_id == "dQw4w9WgXcQ"


# ── Output formatting ────────────────────────────────────────────────────────


def test_build_output_headers_and_failed_section():
    job = pipeline.new_job("https://youtu.be/dQw4w9WgXcQ\nhttps://youtu.be/abcdefghijk")
    job.items[0].status = "done"
    job.items[0].title = "First title"
    job.items[0].transcript = "Bonjour le monde"
    job.items[1].status = "error"
    job.items[1].error = "no captions: Transcript unavailable"
    text = pipeline.build_output(job)
    assert "## First title\nhttps://youtu.be/dQw4w9WgXcQ\n\nBonjour le monde\n" in text
    assert "> ⚠ Failed:" in text
    assert "> - https://youtu.be/abcdefghijk — no captions: Transcript unavailable" in text


# ── Per-step helpers ─────────────────────────────────────────────────────────


def test_fetch_captions_parses_json(monkeypatch):
    captured = {}

    async def fake_run(cmd, timeout, env):
        captured["cmd"] = cmd
        return 0, json.dumps({
            "video_id": "dQw4w9WgXcQ",
            "title": "My Title",
            "transcript": "hello world",
        }) + "\n", ""

    monkeypatch.setattr(pipeline, "_run_cmd", fake_run)
    item = pipeline.Item(url="https://youtu.be/dQw4w9WgXcQ", video_id="dQw4w9WgXcQ")
    title, transcript = asyncio.run(pipeline._fetch_captions(item, {}))
    assert title == "My Title"
    assert transcript == "hello world"
    assert captured["cmd"][1:4] == ["get-transcript", item.url, "--format"]
    assert captured["cmd"][4] == "json"


def test_fetch_captions_raises_on_cli_error(monkeypatch):
    async def fake_run(cmd, timeout, env):
        return 1, "", "Error: Transcript unavailable for video: dQw4w9WgXcQ\n"

    monkeypatch.setattr(pipeline, "_run_cmd", fake_run)
    item = pipeline.Item(url="https://youtu.be/dQw4w9WgXcQ", video_id="dQw4w9WgXcQ")
    try:
        asyncio.run(pipeline._fetch_captions(item, {}))
        assert False, "expected StepError"
    except pipeline.StepError as exc:
        assert "Transcript unavailable" in str(exc)


def test_download_audio_uses_ytdlp_and_reads_title(tmp_path, monkeypatch):
    captured = {}

    async def fake_run(cmd, timeout, env):
        captured["cmd"] = cmd
        out_idx = cmd.index("-o")
        out_dir = Path(cmd[out_idx + 1]).parent
        (out_dir / "audio.mp3").write_bytes(b"fake-mp3")
        (out_dir / "audio.info.json").write_text(json.dumps({"title": "Downloaded Title"}))
        return 0, "", ""

    monkeypatch.setattr(pipeline, "_run_cmd", fake_run)
    item = pipeline.Item(url="https://www.youtube.com/shorts/abcdefghijk", video_id="abcdefghijk")
    path, title = asyncio.run(pipeline._download_audio(item, tmp_path, {}))
    assert path == tmp_path / "audio.mp3"
    assert title == "Downloaded Title"
    cmd = captured["cmd"]
    assert cmd[1:4] == ["-f", "bestaudio/best", "-x"]
    assert "mp3" in cmd
    assert item.url in cmd


def test_transcribe_audio_command_shapes(monkeypatch):
    calls = []

    async def fake_run(cmd, timeout, env):
        calls.append(cmd)
        return 0, "transcribed text\n", ""

    monkeypatch.setattr(pipeline, "_run_cmd", fake_run)
    job = pipeline.Job(
        job_id="j", method="engine", engine="tinyasr", language="auto", model="medium"
    )
    text = asyncio.run(pipeline._transcribe_audio(Path("/tmp/a.mp3"), job, {}))
    assert text == "transcribed text"
    tiny_cmd = calls[-1]
    assert tiny_cmd[1:4] == ["transcribe", "/tmp/a.mp3", "-F"]
    assert tiny_cmd[tiny_cmd.index("-e") + 1] == "tinyasr"
    assert "-m" not in tiny_cmd

    job.engine = "local"
    job.model = "small"
    job.language = "fr"
    asyncio.run(pipeline._transcribe_audio(Path("/tmp/a.mp3"), job, {}))
    local_cmd = calls[-1]
    assert local_cmd[local_cmd.index("-e") + 1] == "local"
    assert local_cmd[local_cmd.index("-m") + 1] == "small"
    assert local_cmd[local_cmd.index("-l") + 1] == "fr"


def test_transcribe_audio_raises_with_stderr(monkeypatch):
    async def fake_run(cmd, timeout, env):
        return 1, "", "Error: TinyASR does not support language 'ja'\n"

    monkeypatch.setattr(pipeline, "_run_cmd", fake_run)
    job = pipeline.Job(job_id="j", method="engine", engine="tinyasr", language="ja", model="medium")
    try:
        asyncio.run(pipeline._transcribe_audio(Path("/tmp/a.mp3"), job, {}))
        assert False, "expected StepError"
    except pipeline.StepError as exc:
        assert "TinyASR does not support" in str(exc)


# ── Full job runner ──────────────────────────────────────────────────────────


def _patch_runner(monkeypatch, *, captions_result, transcribe_result="from engine"):
    calls = {"captions": 0, "download": 0, "transcribe": 0}

    async def fake_captions(item, env):
        calls["captions"] += 1
        if isinstance(captions_result, Exception):
            raise captions_result
        return captions_result

    async def fake_download(item, tmpdir, env):
        calls["download"] += 1
        path = tmpdir / "audio.mp3"
        path.write_bytes(b"x")
        return path, "Downloaded Title"

    async def fake_transcribe(audio, job, env):
        calls["transcribe"] += 1
        if isinstance(transcribe_result, Exception):
            raise transcribe_result
        return transcribe_result

    monkeypatch.setattr(pipeline, "_fetch_captions", fake_captions)
    monkeypatch.setattr(pipeline, "_download_audio", fake_download)
    monkeypatch.setattr(pipeline, "_transcribe_audio", fake_transcribe)
    return calls


def test_run_job_uses_captions_when_available(monkeypatch):
    calls = _patch_runner(monkeypatch, captions_result=("Caption Title", "caption text"))
    job = pipeline.new_job("https://youtu.be/dQw4w9WgXcQ", engine="tinyasr")
    asyncio.run(pipeline.run_job(job))
    assert job.status == "done"
    assert job.items[0].status == "done"
    assert job.items[0].source == "captions"
    assert job.items[0].title == "Caption Title"
    assert calls == {"captions": 1, "download": 0, "transcribe": 0}
    assert "## Caption Title" in pipeline.build_output(job)


def test_run_job_falls_back_to_engine_when_captions_missing(monkeypatch):
    calls = _patch_runner(
        monkeypatch,
        captions_result=pipeline.StepError("Transcript unavailable"),
        transcribe_result="tinyasr text",
    )
    job = pipeline.new_job("https://youtube.com/shorts/abcdefghijk", engine="tinyasr")
    asyncio.run(pipeline.run_job(job))
    item = job.items[0]
    assert item.status == "done"
    assert item.source == "tinyasr"
    assert item.title == "Downloaded Title"
    assert item.transcript == "tinyasr text"
    assert calls == {"captions": 1, "download": 1, "transcribe": 1}
    assert "## Downloaded Title" in pipeline.build_output(job)


def test_run_job_captions_only_reports_missing(monkeypatch):
    calls = _patch_runner(monkeypatch, captions_result=pipeline.StepError("Transcript unavailable"))
    job = pipeline.new_job("https://youtu.be/dQw4w9WgXcQ", method="captions_only")
    asyncio.run(pipeline.run_job(job))
    item = job.items[0]
    assert item.status == "error"
    assert item.error.startswith("no captions:")
    assert calls["download"] == 0


def test_run_job_always_transcribe_skips_captions(monkeypatch):
    calls = _patch_runner(monkeypatch, captions_result=AssertionError("should not be called"))
    job = pipeline.new_job("https://youtu.be/dQw4w9WgXcQ", method="engine", engine="groq")
    asyncio.run(pipeline.run_job(job))
    assert calls == {"captions": 0, "download": 1, "transcribe": 1}
    assert job.items[0].source == "groq"


def test_run_job_transcribe_failure_does_not_abort_batch(monkeypatch):
    _patch_runner(
        monkeypatch,
        captions_result=pipeline.StepError("no captions"),
        transcribe_result=pipeline.StepError("transcribe failed: boom"),
    )
    job = pipeline.new_job("https://youtu.be/dQw4w9WgXcQ\nhttps://youtu.be/abcdefghijk")
    asyncio.run(pipeline.run_job(job))
    assert job.status == "done"
    assert [i.status for i in job.items] == ["error", "error"]
    assert job.to_dict()["failed"] == 2


# ── API guards ───────────────────────────────────────────────────────────────


def test_api_rejects_unknown_engine_and_method():
    client = _client()
    res = client.post("/api/youtube_lab/transcribe", json={
        "urls": "https://youtu.be/dQw4w9WgXcQ", "engine": "nope",
    })
    assert res.status_code == 400
    res = client.post("/api/youtube_lab/transcribe", json={
        "urls": "https://youtu.be/dQw4w9WgXcQ", "method": "nope",
    })
    assert res.status_code == 400


def test_api_rejects_no_valid_url():
    res = _client().post("/api/youtube_lab/transcribe", json={"urls": "hello world"})
    assert res.status_code == 400
    assert "No valid YouTube URL" in res.json()["detail"]


def test_api_unknown_job_is_terminal_gone():
    res = _client().get("/api/youtube_lab/status/does-not-exist")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "done"
    assert data["gone"] is True


def test_api_busy_guard_and_engines(monkeypatch):
    job = pipeline.new_job("https://youtu.be/dQw4w9WgXcQ")
    monkeypatch.setitem(plugin._jobs, job.job_id, job)
    assert plugin._is_busy() is True
    res = _client().post("/api/youtube_lab/transcribe", json={
        "urls": "https://youtu.be/dQw4w9WgXcQ",
    })
    assert res.status_code == 409
    plugin._jobs.pop(job.job_id, None)

    data = _client().get("/api/youtube_lab/engines").json()
    ids = [e["id"] for e in data["engines"]]
    assert ids == list(pipeline.ENGINES)
    assert [m["id"] for m in data["methods"]] == list(pipeline.METHODS)
