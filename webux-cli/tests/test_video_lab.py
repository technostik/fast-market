"""Video Lab: file listing, guards, CLI command shape and the shared meta log."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from webux.video_lab import plugin

ASS = """[Script Info]
ScriptType: v4.00+

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Bonjour le monde
"""


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(plugin.router, prefix="/api/video_lab")
    return TestClient(app)


def _fake_config(root: Path):
    return lambda profile=None: {
        "video_source_path": str(root),
        "video_extensions": "mp4,mkv",
        "language": "fr",
        "model": "medium",
        "transcript_mode": "groq",
    }


async def _fake_duration(path: str) -> float:
    return 42.0


def _patch_common(monkeypatch, root: Path):
    monkeypatch.setattr(plugin, "_load_publish_cfg", _fake_config(root))
    monkeypatch.setattr(plugin, "resolve_profile", lambda: "test")
    monkeypatch.setattr(plugin, "_get_video_duration_cli", _fake_duration)


# ── listing ─────────────────────────────────────────────────────────────────


def test_list_files_hides_intermediates_and_produced_outputs(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    for name in ("a.mp4", "b.ogg", "notes.txt", "a_nosilence.mp4", "c_cut.mkv",
                 "no_signature_x.mp4", "a.ass"):
        (root / name).write_text("x")
    # short_publish already recorded a_nosilence.mp4 as a produced file.
    (root / "b-meta.json").write_text(json.dumps({
        "files": {"no_silence": str(root / "a_nosilence.mp4")},
        "completed_steps": [0, 1],
    }))

    _patch_common(monkeypatch, root)
    res = _client().get("/api/video_lab/list-files")
    assert res.status_code == 200
    names = [item["name"] for item in res.json()["files"]]
    assert "a.mp4" in names
    assert "b.ogg" in names
    assert "notes.txt" not in names
    assert "a_nosilence.mp4" not in names
    assert "c_cut.mkv" not in names
    assert "no_signature_x.mp4" not in names
    kinds = {item["name"]: item["kind"] for item in res.json()["files"]}
    assert kinds["b.ogg"] == "audio"
    assert kinds["a.mp4"] == "video"


def test_list_files_reports_processed_artifacts(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    (root / "a.ass").write_text(ASS)
    (root / "a-meta.json").write_text(json.dumps({
        "completed_steps": [0, 1],
        "files": {"transcript": str(root / "a.ass")},
    }))
    _patch_common(monkeypatch, root)
    files = _client().get("/api/video_lab/list-files").json()["files"]
    assert files[0]["processed"]["remove_silence"] is True
    assert files[0]["processed"]["subtitles"] is True
    assert files[0]["processed"]["json"] is False


def test_list_files_rejects_path_outside_source_root(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _patch_common(monkeypatch, root)
    res = _client().get("/api/video_lab/list-files", params={"path": str(outside)})
    assert res.status_code == 403


# ── start guards ────────────────────────────────────────────────────────────


def test_start_rejects_audio_remove_silence(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.ogg").write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/start", json={
        "source": str(root / "a.ogg"), "do_remove_silence": True,
    })
    assert res.status_code == 400
    assert "audio" in res.json()["detail"].lower()


def test_start_requires_an_operation(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/start", json={
        "source": str(root / "a.mp4"),
        "do_remove_silence": False,
        "do_extract_subtitles": False,
        "do_extract_json": False,
    })
    assert res.status_code == 400


def test_start_rejects_source_outside_root(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    outside = tmp_path / "elsewhere.mp4"
    outside.write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/start", json={"source": str(outside)})
    assert res.status_code == 403


def test_start_rejects_when_busy(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    _patch_common(monkeypatch, root)
    job = plugin.LabJob(
        job_id="busy", source=str(root / "a.mp4"), profile="test",
        language="fr", model="medium", use_modal=False,
        do_remove_silence=False, do_extract_subtitles=True, do_extract_json=False,
    )
    monkeypatch.setattr(plugin, "_jobs", {"busy": job})
    res = _client().post("/api/video_lab/start", json={"source": str(root / "a.mp4")})
    assert res.status_code == 409


def test_status_unknown_job_is_terminal():
    res = _client().get("/api/video_lab/status/nope")
    assert res.status_code == 200
    assert res.json()["status"] == "done"
    assert res.json()["gone"] is True


# ── meta log shared with short_publish ──────────────────────────────────────


def test_write_meta_preserves_short_publish_fields(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    (root / "a-meta.json").write_text(json.dumps({
        "source": str(source),
        "title": "Titre",
        "description": "Desc",
        "completed_steps": [2, 3, 4],
        "files": {"subtitled": str(root / "a_subtitled.mp4")},
        "do_burn_subtitles": True,
        "subtitle_position": "top",
    }))
    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", use_modal=False, do_remove_silence=True,
        do_extract_subtitles=True, do_extract_json=False,
        operations=["remove_silence", "extract_subtitles"],
    )
    job.files["no_silence"] = str(root / "a_nosilence.mp4")
    job.completed_steps.add(0)
    job.status = "done"
    plugin._write_meta(job, final=True)

    meta = json.loads((root / "a-meta.json").read_text(encoding="utf-8"))
    assert meta["title"] == "Titre"
    assert meta["description"] == "Desc"
    assert meta["do_burn_subtitles"] is True
    assert meta["subtitle_position"] == "top"
    assert meta["files"]["subtitled"].endswith("a_subtitled.mp4")
    assert meta["files"]["no_silence"].endswith("a_nosilence.mp4")
    assert meta["completed_steps"] == [0, 2, 3, 4]
    assert meta["video_lab"]["operations"] == ["remove_silence", "extract_subtitles"]
    assert len(meta["video_lab"]["runs"]) == 1


# ── command shape + full job ────────────────────────────────────────────────


def _install_fake_runner(monkeypatch, calls: list[list[str]]):
    async def fake_run_step(job, step, cmd):
        calls.append(list(cmd))
        if "remove-silence" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_text("v")
        else:
            out = Path(cmd[cmd.index("-o") + 1])
            formats = cmd[cmd.index("-f") + 1].split(",")
            base = out.with_suffix("")
            if "ass" in formats:
                Path(str(base) + ".ass").write_text(ASS)
            if "json" in formats:
                Path(str(base) + ".json").write_text("{}")
            if "txt" in formats:
                Path(str(base) + ".txt").write_text("Bonjour le monde")
        return 0

    monkeypatch.setattr(plugin, "_run_step", fake_run_step)


def test_job_runs_steps_and_writes_meta(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_fake_runner(monkeypatch, calls)

    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", use_modal=True, do_remove_silence=True,
        do_extract_subtitles=True, do_extract_json=True,
        steps=plugin._build_steps(plugin.StartRequest(
            source=str(source), do_remove_silence=True,
            do_extract_subtitles=True, do_extract_json=True,
        )),
        operations=["remove_silence", "extract_subtitles", "extract_json"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "done", job.error
    assert job.completed_steps == {0, 1}
    assert job.files["no_silence"].endswith("a_nosilence.mp4")
    assert job.files["transcript"].endswith("a.ass")
    assert job.files["transcript_json"].endswith("a.json")
    assert (root / "a_transcript.txt").read_text(encoding="utf-8").strip() == "Bonjour le monde"

    # Silence gets --modal, transcription with JSON is forced local.
    assert "--modal" in calls[0]
    assert "--modal" not in calls[1]
    assert "ass,json" in calls[1]
    # Transcription reads the silence-free file, outputs keep the source stem.
    assert calls[1][calls[1].index("extract-transcript") + 1].endswith("a_nosilence.mp4")
    assert calls[1][calls[1].index("-o") + 1].endswith("a.ass")

    meta = json.loads((root / "a-meta.json").read_text(encoding="utf-8"))
    assert meta["completed_steps"] == [0, 1]
    assert meta["video_lab"]["last_status"] == "done"
    assert meta["video_lab"]["outputs"]["transcript_json"].endswith("a.json")
    assert meta["transcript_text"].strip() == "Bonjour le monde"


def test_ass_only_transcription_uses_modal(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_fake_runner(monkeypatch, calls)

    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", use_modal=True, do_remove_silence=False,
        do_extract_subtitles=True, do_extract_json=False,
        steps=[plugin.LabStep("Extract subtitles (ASS)")],
        operations=["extract_subtitles"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "done", job.error
    assert "--modal" in calls[0]
    assert calls[0][calls[0].index("-f") + 1] == "ass"


def test_job_failure_is_recorded_in_meta(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)

    async def failing(job, step, cmd):
        step.output = "boom"
        return 1

    monkeypatch.setattr(plugin, "_run_step", failing)
    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", use_modal=False, do_remove_silence=True,
        do_extract_subtitles=False, do_extract_json=False,
        steps=[plugin.LabStep("Remove silence")],
        operations=["remove_silence"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "error"
    meta = json.loads((root / "a-meta.json").read_text(encoding="utf-8"))
    assert meta["video_lab"]["last_status"] == "error"
    assert "boom" in meta["video_lab"]["runs"][0]["error"]
    assert meta["completed_steps"] == []


# ── TXT extraction ──────────────────────────────────────────────────────────


def test_txt_only_writes_canonical_sidecar(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_fake_runner(monkeypatch, calls)

    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", use_modal=False, do_extract_txt=True,
        steps=[plugin.LabStep("Extract subtitles (TXT)")],
        operations=["extract_txt"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "done", job.error
    assert job.files["transcript_txt"].endswith("a_transcript.txt")
    assert (root / "a_transcript.txt").read_text(encoding="utf-8").strip() == "Bonjour le monde"
    assert "transcript" not in job.files
    assert job.completed_steps == set()  # no ASS: short_publish must not skip step 1
    assert calls[0][calls[0].index("-f") + 1] == "txt"
    assert calls[0][calls[0].index("-o") + 1].endswith("a_transcript.txt")


def test_txt_json_multi_format_renames_txt_sidecar(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_fake_runner(monkeypatch, calls)

    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", use_modal=True, do_extract_txt=True,
        do_extract_json=True,
        steps=[plugin.LabStep("Extract subtitles (TXT + JSON)")],
        operations=["extract_txt", "extract_json"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "done", job.error
    assert (root / "a_transcript.txt").read_text(encoding="utf-8").strip() == "Bonjour le monde"
    assert (root / "a.json").exists()
    assert not (root / "a.txt").exists()
    assert job.completed_steps == set()
    # Multi-format is local-only, so the Modal checkbox is dropped.
    assert "--modal" not in calls[0]
    assert calls[0][calls[0].index("-f") + 1] == "txt,json"


# ── Groq engine ─────────────────────────────────────────────────────────────


def test_groq_ass_uses_modal_and_flag(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_fake_runner(monkeypatch, calls)

    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", transcript_engine="groq", use_modal=True,
        do_extract_subtitles=True,
        steps=[plugin.LabStep("Extract subtitles (ASS) · Groq")],
        operations=["extract_subtitles"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "done", job.error
    assert "--use-groq" in calls[0]
    assert "--modal" in calls[0]  # Modal supports Groq for ASS
    meta = json.loads((root / "a-meta.json").read_text(encoding="utf-8"))
    assert meta["video_lab"]["runs"][0]["transcript_engine"] == "groq"


def test_groq_json_stays_local(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_fake_runner(monkeypatch, calls)

    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", transcript_engine="groq", use_modal=True,
        do_extract_json=True,
        steps=[plugin.LabStep("Extract subtitles (JSON) · Groq")],
        operations=["extract_json"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "done", job.error
    assert "--use-groq" in calls[0]
    assert "--modal" not in calls[0]


def test_groq_txt_stays_local_because_modal_groq_is_ass_only(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_fake_runner(monkeypatch, calls)

    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", transcript_engine="groq", use_modal=True,
        do_extract_txt=True,
        steps=[plugin.LabStep("Extract subtitles (TXT) · Groq")],
        operations=["extract_txt"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "done", job.error
    assert "--use-groq" in calls[0]
    assert "--modal" not in calls[0]


def test_config_exposes_transcript_mode(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    _patch_common(monkeypatch, root)
    data = _client().get("/api/video_lab/config").json()
    assert data["transcript_mode"] == "groq"


def test_start_rejects_unknown_transcript_engine(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/start", json={
        "source": str(root / "a.mp4"),
        "transcript_engine": "whisper-large-v3",
    })
    assert res.status_code == 400
    assert "engine" in res.json()["detail"].lower()
