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


def test_list_files_all_includes_intermediates_and_produced_outputs(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    for name in ("a.mp4", "b.ogg", "notes.txt", "a_nosilence.mp4", "c_cut.mkv",
                 "no_signature_x.mp4", "a.ass"):
        (root / name).write_text("x")
    (root / "b-meta.json").write_text(json.dumps({
        "files": {"no_silence": str(root / "a_nosilence.mp4")},
        "completed_steps": [0, 1],
    }))

    _patch_common(monkeypatch, root)
    res = _client().get("/api/video_lab/list-files", params={"all": "1"})
    assert res.status_code == 200
    names = [item["name"] for item in res.json()["files"]]
    assert "a.mp4" in names
    assert "b.ogg" in names
    assert "a_nosilence.mp4" in names
    assert "c_cut.mkv" in names
    assert "no_signature_x.mp4" in names
    assert "notes.txt" not in names
    assert "a.ass" not in names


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


def test_start_forwards_silence_overrides(tmp_path, monkeypatch):
    """The UI threshold/min-silence must reach the job, not just the step label."""
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_jobs", {})

    async def noop(job):
        return None

    monkeypatch.setattr(plugin, "_run_job", noop)
    res = _client().post("/api/video_lab/start", json={
        "source": str(root / "a.mp4"),
        "do_remove_silence": True,
        "do_extract_subtitles": False,
        "silence_threshold": -50,
        "silence_min_duration": 150,
    })
    assert res.status_code == 200, res.text
    job = plugin._jobs[res.json()["job_id"]]
    assert job.silence_threshold == -50
    assert job.silence_min_duration == 150
    assert job.steps[0].name == "Remove silence (threshold -50 dB, min 150 ms)"


def test_run_step_survives_a_very_long_progress_line(tmp_path):
    """ffmpeg/MoviePy progress uses '\\r', so a line can exceed asyncio's 64 KiB
    StreamReader limit. readline() then raised
    'ValueError: Separator is not found, and chunk exceed the limit'."""
    job = plugin.LabJob(
        job_id="j", source=str(tmp_path / "a.mp4"), profile="test",
        language="fr", model="medium",
    )
    step = plugin.LabStep("noisy")
    code = (
        "import sys\n"
        "for i in range(20000):\n"
        "    sys.stderr.write('progress %d\\r' % i)\n"
        "sys.stderr.write('done\\n')\n"
    )
    rc = asyncio.run(plugin._run_step(job, step, [sys.executable, "-c", code], timeout=30))
    assert rc == 0
    assert "done" in step.output
    assert "progress 19999" in step.output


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


def test_job_passes_silence_overrides_to_cli(tmp_path, monkeypatch):
    """The per-job threshold/min-silence must reach the CLI, not just the label."""
    root = tmp_path / "videos"
    root.mkdir()
    source = root / "a.mp4"
    source.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_fake_runner(monkeypatch, calls)

    job = plugin.LabJob(
        job_id="j", source=str(source), profile="test", language="fr",
        model="medium", use_modal=False, do_remove_silence=True,
        silence_threshold=-50.0, silence_min_duration=150.0,
        steps=[plugin.LabStep("Remove silence")],
        operations=["remove_silence"],
    )
    asyncio.run(plugin._run_job(job))

    assert job.status == "done", job.error
    cmd = calls[0]
    assert cmd[cmd.index("--threshold") + 1] == "-50"
    assert cmd[cmd.index("--min-silence-duration") + 1] == "150"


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


# ── merge ───────────────────────────────────────────────────────────────────


def _run_endpoint(coro_factory):
    """Run an endpoint coroutine and wait for its background job to finish."""
    async def runner():
        plugin._jobs.clear()
        response = await coro_factory()
        for _ in range(200):
            if not any(job.status == "running" for job in plugin._jobs.values()):
                break
            await asyncio.sleep(0.01)
        return response

    return asyncio.run(runner())


def _install_command_runner(monkeypatch, calls: list[list[str]]):
    async def fake_run_step(job, step, cmd, timeout=None):
        calls.append(list(cmd))
        Path(cmd[cmd.index("-o") + 1]).write_text("out")
        return 0

    monkeypatch.setattr(plugin, "_run_step", fake_run_step)


def test_merge_runs_stream_copy_in_the_chosen_order(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    first = root / "a.mp4"
    second = root / "b.mp4"
    first.write_text("x")
    second.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_command_runner(monkeypatch, calls)

    response = _run_endpoint(lambda: plugin.merge(plugin.MergeRequest(
        sources=[str(second), str(first)], profile="test",
    )))

    assert response["output"].endswith("b_merged.mp4")
    cmd = calls[0]
    assert cmd[1:4] == ["concat", "--copy", "-o"]
    assert cmd[5:] == [str(second.resolve()), str(first.resolve())]
    job = plugin._jobs[response["job_id"]]
    assert job.kind == "merge"
    assert job.status == "done"
    assert job.files["merge"] == response["output"]


def test_merge_requires_two_clips(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    clip = root / "a.mp4"
    clip.write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/merge", json={"sources": [str(clip)]})
    assert res.status_code == 400


def test_merge_rejects_duplicates(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    clip = root / "a.mp4"
    clip.write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/merge", json={
        "sources": [str(clip), str(clip)],
    })
    assert res.status_code == 400
    assert "duplicate" in res.json()["detail"].lower()


def test_merge_rejects_mixed_audio_and_video(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    (root / "b.ogg").write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/merge", json={
        "sources": [str(root / "a.mp4"), str(root / "b.ogg")],
    })
    assert res.status_code == 400
    assert "mix" in res.json()["detail"].lower()


def test_merge_rejects_mixed_containers(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    (root / "b.mkv").write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/merge", json={
        "sources": [str(root / "a.mp4"), str(root / "b.mkv")],
    })
    assert res.status_code == 400
    assert "one format" in res.json()["detail"]


def test_merge_output_collision_gets_a_suffix(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    first = root / "a.mp4"
    second = root / "b.mp4"
    first.write_text("x")
    second.write_text("x")
    (root / "b_merged.mp4").write_text("existing")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_command_runner(monkeypatch, calls)

    response = _run_endpoint(lambda: plugin.merge(plugin.MergeRequest(
        sources=[str(second), str(first)], profile="test",
    )))
    assert response["output"].endswith("b_merged (2).mp4")


def test_merge_output_cannot_escape_the_source_root(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    (root / "b.mp4").write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/merge", json={
        "sources": [str(root / "a.mp4"), str(root / "b.mp4")],
        "output": "../evil",
    })
    assert res.status_code == 400


def test_merge_rejects_when_busy(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    (root / "b.mp4").write_text("x")
    _patch_common(monkeypatch, root)
    job = plugin.LabJob(
        job_id="busy", source=str(root / "a.mp4"), profile="test",
        language="fr", model="medium",
    )
    monkeypatch.setattr(plugin, "_jobs", {"busy": job})
    res = _client().post("/api/video_lab/merge", json={
        "sources": [str(root / "a.mp4"), str(root / "b.mp4")],
    })
    assert res.status_code == 409


# ── podcast + backgrounds ───────────────────────────────────────────────────


def _background_root(tmp_path: Path) -> Path:
    root = tmp_path / "background"
    root.mkdir()
    (root / "loop.mp4").write_text("x")
    return root


def test_podcast_builds_the_full_command(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    background_root = _background_root(tmp_path)
    background = background_root / "loop.mp4"
    first = root / "a.ogg"
    second = root / "b.ogg"
    first.write_text("x")
    second.write_text("x")
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_background_root", lambda: background_root)
    monkeypatch.setattr(plugin, "_background_path", lambda: str(background_root))
    calls: list[list[str]] = []
    _install_command_runner(monkeypatch, calls)

    response = _run_endpoint(lambda: plugin.podcast(plugin.PodcastRequest(
        sources=[str(first), str(second)],
        background=str(background),
        threshold=-30,
        min_silence_duration=120,
        do_remove_silence=True,
        profile="test",
    )))

    assert response["output"].endswith("a_podcast.mp4")
    cmd = calls[0]
    assert "podcast" in cmd
    assert cmd[cmd.index("--background") + 1] == str(background.resolve())
    assert cmd[cmd.index("--threshold") + 1] == "-30"
    assert cmd[cmd.index("--min-silence-duration") + 1] == "120"
    assert "--no-remove-silence" not in cmd
    assert cmd[-2:] == [str(first.resolve()), str(second.resolve())]
    job = plugin._jobs[response["job_id"]]
    assert job.kind == "podcast"
    assert job.files["podcast"] == response["output"]


def test_podcast_can_skip_silence_removal(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    background_root = _background_root(tmp_path)
    audio = root / "a.ogg"
    audio.write_text("x")
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_background_root", lambda: background_root)
    calls: list[list[str]] = []
    _install_command_runner(monkeypatch, calls)

    _run_endpoint(lambda: plugin.podcast(plugin.PodcastRequest(
        sources=[str(audio)],
        background=str(background_root / "loop.mp4"),
        do_remove_silence=False,
        profile="test",
    )))
    assert "--no-remove-silence" in calls[0]


def test_podcast_accepts_video_sources(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    background_root = _background_root(tmp_path)
    video = root / "a.mp4"
    video.write_text("x")
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_background_root", lambda: background_root)
    calls: list[list[str]] = []
    _install_command_runner(monkeypatch, calls)

    response = _run_endpoint(lambda: plugin.podcast(plugin.PodcastRequest(
        sources=[str(video)],
        background=str(background_root / "loop.mp4"),
        profile="test",
    )))

    assert response["output"].endswith("a_podcast.mp4")
    assert calls[0][-1] == str(video.resolve())


def test_extract_audio_builds_the_command(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    first = root / "a.mp4"
    second = root / "b.mp4"
    first.write_text("x")
    second.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_command_runner(monkeypatch, calls)

    response = _run_endpoint(lambda: plugin.extract_audio(plugin.ExtractAudioRequest(
        sources=[str(first), str(second)],
        threshold=-30,
        min_silence_duration=120,
        do_remove_silence=True,
        profile="test",
    )))

    assert response["output"].endswith("a_audio.ogg")
    cmd = calls[0]
    assert "extract-audio" in cmd
    assert cmd[cmd.index("-o") + 1] == response["output"]
    assert cmd[cmd.index("--threshold") + 1] == "-30"
    assert cmd[cmd.index("--min-silence-duration") + 1] == "120"
    assert "--no-remove-silence" not in cmd
    assert cmd[-2:] == [str(first.resolve()), str(second.resolve())]
    job = plugin._jobs[response["job_id"]]
    assert job.kind == "audio"
    assert job.files["audio"] == response["output"]


def test_extract_audio_can_skip_silence_removal(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    audio = root / "a.ogg"
    audio.write_text("x")
    _patch_common(monkeypatch, root)
    calls: list[list[str]] = []
    _install_command_runner(monkeypatch, calls)

    _run_endpoint(lambda: plugin.extract_audio(plugin.ExtractAudioRequest(
        sources=[str(audio)],
        do_remove_silence=False,
        profile="test",
    )))
    assert "--no-remove-silence" in calls[0]


def test_extract_audio_rejects_a_mixed_run(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    (root / "b.ogg").write_text("x")
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/extract-audio", json={
        "sources": [str(root / "a.mp4"), str(root / "b.ogg")],
    })
    assert res.status_code == 400
    assert "mix" in res.json()["detail"].lower()


def test_podcast_rejects_background_outside_its_root(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.ogg").write_text("x")
    outside = tmp_path / "outside.mp4"
    outside.write_text("x")
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_background_root", lambda: _background_root(tmp_path))
    res = _client().post("/api/video_lab/podcast", json={
        "sources": [str(root / "a.ogg")],
        "background": str(outside),
    })
    assert res.status_code == 403


def test_list_backgrounds_only_lists_videos(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    background_root = _background_root(tmp_path)
    (background_root / "voice.ogg").write_text("x")
    outside = tmp_path / "outside.mp4"
    outside.write_text("x")
    (background_root / "escape.mp4").symlink_to(outside)
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_background_root", lambda: background_root)
    monkeypatch.setattr(plugin, "_background_path", lambda: str(background_root))

    data = _client().get("/api/video_lab/list-backgrounds").json()
    names = [item["name"] for item in data["files"]]
    assert names == ["loop.mp4"]
    assert data["source_path"] == str(background_root)


def test_list_backgrounds_reports_a_missing_folder(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    missing = tmp_path / "nope"
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_background_root", lambda: missing)
    monkeypatch.setattr(plugin, "_background_path", lambda: str(missing))

    data = _client().get("/api/video_lab/list-backgrounds").json()
    assert data["files"] == []
    assert "not found" in data["error"]


def test_preview_background_scope_is_path_checked(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    background_root = _background_root(tmp_path)
    background = background_root / "loop.mp4"
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_background_root", lambda: background_root)

    ok = _client().get("/api/video_lab/preview", params={
        "file": str(background), "scope": "background",
    })
    assert ok.status_code == 200
    denied = _client().get("/api/video_lab/preview", params={
        "file": str(background), "scope": "source",
    })
    assert denied.status_code == 403


def test_config_posts_the_background_path_to_the_shared_file(tmp_path, monkeypatch):
    import yaml

    root = tmp_path / "videos"
    root.mkdir()
    _patch_common(monkeypatch, root)
    config_path = tmp_path / "webux" / "config.yaml"
    config_path.parent.mkdir()
    config_path.write_text(
        "theme: {accent: '#fff'}\nvideo_lab: {other: 1}\n", encoding="utf-8"
    )
    monkeypatch.setattr(plugin, "_webux_shared_config_path", lambda: config_path)

    res = _client().post("/api/video_lab/config", json={
        "background_path": str(tmp_path / "background"),
    })
    assert res.status_code == 200
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert data["video_lab"]["background_path"] == str(tmp_path / "background")
    assert data["video_lab"]["other"] == 1
    assert data["theme"]["accent"] == "#fff"


def test_config_exposes_the_background_path(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_background_path", lambda: "/tmp/backgrounds")
    data = _client().get("/api/video_lab/config").json()
    assert data["background_path"] == "/tmp/backgrounds"
    assert data["background_root"] == "/tmp/backgrounds"



def test_save_silence_defaults_preserves_other_video_config_keys(tmp_path, monkeypatch):
    import yaml

    root = tmp_path / "videos"
    root.mkdir()
    _patch_common(monkeypatch, root)
    config_path = tmp_path / "video" / "config.yaml"
    config_path.parent.mkdir()
    config_path.write_text(
        "remove_silence:\n"
        "  threshold: -60\n"
        "  min_silence_duration: 200\n"
        "  transcript_tolerance: 0.4\n"
        "other_section:\n"
        "  keep: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        plugin, "get_tool_config_path", lambda tool, profile=None: config_path
    )

    async def fake_defaults(profile):
        return {"threshold": -40.0, "min_silence_duration": 120.0}

    monkeypatch.setattr(plugin, "_effective_silence_defaults", fake_defaults)

    res = _client().post("/api/video_lab/silence-defaults", json={
        "threshold": -40,
        "min_silence_duration": 120,
    })
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["profile"] == "test"
    assert body["silence_defaults"] == {"threshold": -40.0, "min_silence_duration": 120.0}
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert data["remove_silence"]["threshold"] == -40.0
    assert data["remove_silence"]["min_silence_duration"] == 120.0
    assert data["remove_silence"]["transcript_tolerance"] == 0.4
    assert data["other_section"]["keep"] is True


def test_save_silence_defaults_rejects_negative_min_duration(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    _patch_common(monkeypatch, root)
    res = _client().post("/api/video_lab/silence-defaults", json={
        "threshold": -40,
        "min_silence_duration": -10,
    })
    assert res.status_code == 400


def test_start_with_default_silence_leaves_overrides_empty(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").write_text("x")
    _patch_common(monkeypatch, root)
    monkeypatch.setattr(plugin, "_jobs", {})

    async def noop(job):
        return None

    monkeypatch.setattr(plugin, "_run_job", noop)
    res = _client().post("/api/video_lab/start", json={
        "source": str(root / "a.mp4"),
        "do_remove_silence": True,
        "do_extract_subtitles": False,
        "silence_threshold": None,
        "silence_min_duration": None,
    })
    assert res.status_code == 200, res.text
    job = plugin._jobs[res.json()["job_id"]]
    assert job.silence_threshold is None
    assert job.silence_min_duration is None
    assert job.steps[0].name == "Remove silence"


# ── advertisement builder (TTS + slideshow) ─────────────────────────────────


def _patch_ad(monkeypatch, tmp_path, root):
    _patch_common(monkeypatch, root)
    images = tmp_path / "images"
    images.mkdir(exist_ok=True)
    ads = tmp_path / "ads"

    async def engines():
        return ["neutts", "kokoro"]

    monkeypatch.setattr(plugin, "_ad_images_path", lambda: str(images))
    monkeypatch.setattr(plugin, "_ad_images_root", lambda: images.resolve())
    monkeypatch.setattr(plugin, "_ad_dir", lambda profile: ads)
    monkeypatch.setattr(plugin, "_ad_overlay_defaults", lambda profile=None: {
        "position": "bottom-center", "font": "DejaVuSans", "size": "fit",
        "fg": "white", "bg": "black", "effect": "band", "style": "bold",
        "band_size": 8, "size_pct": 100, "offset_text": 0, "offset_band": 0,
    })
    monkeypatch.setattr(plugin, "_sound_engines", engines)
    monkeypatch.setattr(plugin, "_sound_default_engine", lambda profile=None: "neutts")
    return images, ads


def _install_ad_runner(monkeypatch, calls: list[list[str]]):
    async def fake_run_step(job, step, cmd, timeout=None):
        calls.append(list(cmd))
        out = cmd[cmd.index("--output") + 1] if "--output" in cmd else cmd[cmd.index("-o") + 1]
        Path(out).write_text("out")
        return 0

    monkeypatch.setattr(plugin, "_run_step", fake_run_step)


def test_ad_draft_persists_on_disk_and_is_restored(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, ads = _patch_ad(monkeypatch, tmp_path, root)
    (images / "a.png").write_text("x")

    draft = {
        "text": "Bonjour, découvrez notre offre.",
        "engine": "kokoro", "voice": "ff_siwis", "language": "fr",
        "speed": 1.1, "accelerate": 1.0,
        "images": [str(images / "a.png")],
        "durations": [2.5],
        "aspect": "9:16", "fit": "pad", "fps": 30,
        "overlay_title": "Promo", "overlay_subtitle": "Ce soir",
        "overlay": {
            "position": "top-center", "font": "DejaVuSans", "size": "fit",
            "fg": "yellow", "bg": "black", "effect": "box", "style": "bold",
            "band_size": 10, "size_pct": 110, "offset_text": -8, "offset_band": 4,
        },
        "output": "promo_juin",
    }
    res = _client().post("/api/video_lab/ad/draft", json={"profile": "test", "draft": draft})
    assert res.status_code == 200, res.text
    assert (ads / "draft.json").is_file()

    state = _client().get("/api/video_lab/ad/state", params={"profile": "test"}).json()
    saved = state["draft"]
    assert saved["text"] == draft["text"]
    assert saved["images"] == draft["images"]
    assert saved["durations"] == [2.5]
    assert saved["aspect"] == "9:16" and saved["fit"] == "pad"
    assert saved["overlay_title"] == "Promo"
    assert saved["overlay"]["effect"] == "box"
    assert saved["overlay"]["offset_text"] == -8
    assert saved["overlay"]["offset_band"] == 4
    assert state["tts"]["engines"] == ["neutts", "kokoro"]
    assert state["tts"]["default_engine"] == "neutts"
    assert state["overlay_defaults"]["font"] == "DejaVuSans"


def test_legacy_ad_draft_single_offset_splits_to_both(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, ads = _patch_ad(monkeypatch, tmp_path, root)
    ads.mkdir(exist_ok=True)
    (ads / "draft.json").write_text(json.dumps({
        "text": "old", "overlay": {"effect": "band", "offset": -7},
    }), encoding="utf-8")
    state = _client().get("/api/video_lab/ad/state", params={"profile": "test"}).json()
    assert state["draft"]["overlay"]["offset_text"] == -7
    assert state["draft"]["overlay"]["offset_band"] == -7


def test_advertisement_legacy_request_offset_applies_to_both(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, _ads = _patch_ad(monkeypatch, tmp_path, root)
    image = images / "a.png"
    image.write_text("x")
    calls: list[list[str]] = []
    _install_ad_runner(monkeypatch, calls)
    payload = {
        "text": "hello", "images": [str(image)], "durations": [1.0],
        "overlay_title": "Promo", "overlay_offset": -3,
        "output": "legacy", "profile": "test",
    }
    response = _run_endpoint(lambda: plugin.advertisement(plugin.AdRequest(**payload)))
    slide_cmd = calls[1]
    assert slide_cmd[slide_cmd.index("--overlay-offset-text") + 1] == "-3"
    assert slide_cmd[slide_cmd.index("--overlay-offset-band") + 1] == "-3"


def test_ad_state_restores_last_result_after_restart(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, ads = _patch_ad(monkeypatch, tmp_path, root)
    image = images / "a.png"
    image.write_text("x")
    out = root / "ad.mp4"
    out.write_text("video")
    voice = ads / "voice.wav"
    ads.mkdir(exist_ok=True)
    voice.write_text("audio")
    _client().post("/api/video_lab/ad/draft", json={"profile": "test", "draft": {
        "text": "hello", "images": [str(image)],
        "last_output": str(out), "last_voice": str(voice), "last_error": "",
    }})
    # New process / server restart: only the file on disk remains.
    state = _client().get("/api/video_lab/ad/state", params={"profile": "test"}).json()
    assert state["last_output_exists"] is True
    assert state["last_voice_exists"] is True
    assert state["draft"]["last_output"] == str(out)


def test_list_ad_images_and_preview_scopes(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, ads = _patch_ad(monkeypatch, tmp_path, root)
    (images / "a.png").write_text("x")
    (images / "b.webp").write_text("x")
    (images / "notes.txt").write_text("x")
    ads.mkdir(exist_ok=True)
    (ads / "voice.wav").write_text("audio")

    res = _client().get("/api/video_lab/list-ad-images", params={"profile": "test"})
    assert res.status_code == 200
    names = sorted(item["name"] for item in res.json()["files"])
    assert names == ["a.png", "b.webp"]

    ok = _client().get("/api/video_lab/preview", params={
        "file": str(images / "a.png"), "scope": "images", "profile": "test",
    })
    assert ok.status_code == 200
    ok_voice = _client().get("/api/video_lab/preview", params={
        "file": str(ads / "voice.wav"), "scope": "ad", "profile": "test",
    })
    assert ok_voice.status_code == 200

    outside = tmp_path / "secret.png"
    outside.write_text("x")
    denied = _client().get("/api/video_lab/preview", params={
        "file": str(outside), "scope": "images", "profile": "test",
    })
    assert denied.status_code == 403


def test_advertisement_validation(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, _ads = _patch_ad(monkeypatch, tmp_path, root)
    image = images / "a.png"
    image.write_text("x")
    outside = tmp_path / "outside.png"
    outside.write_text("x")
    base = {
        "text": "hello", "images": [str(image)], "profile": "test",
        "overlay_position": "bottom-center", "overlay_font": "DejaVuSans",
        "overlay_size": "fit", "overlay_fg": "white", "overlay_bg": "black",
        "overlay_effect": "band", "overlay_style": "bold",
        "overlay_band_size": 8, "overlay_size_pct": 100,
        "overlay_offset_text": 0, "overlay_offset_band": 0,
    }

    def post(**overrides):
        payload = dict(base)
        payload.update(overrides)
        return _client().post("/api/video_lab/advertisement", json=payload)

    assert post(text="   ").status_code == 400
    assert post(images=[]).status_code == 400
    assert post(images=[str(outside)]).status_code == 403
    assert post(aspect="4:3").status_code == 400
    assert post(fit="stretch").status_code == 400
    assert post(durations=[1.0, 2.0]).status_code == 400
    assert post(durations=[0]).status_code == 400
    assert post(overlay_subtitle="sub", overlay_title="").status_code == 400
    assert post(overlay_effect="blink").status_code == 400
    assert post(overlay_band_size=150).status_code == 400
    assert post(fps=0).status_code == 400


def test_advertisement_rejects_when_busy(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, _ads = _patch_ad(monkeypatch, tmp_path, root)
    image = images / "a.png"
    image.write_text("x")
    job = plugin.LabJob(
        job_id="busy", source=str(root / "a.mp4"), profile="test",
        language="fr", model="medium",
    )
    monkeypatch.setattr(plugin, "_jobs", {"busy": job})
    res = _client().post("/api/video_lab/advertisement", json={
        "text": "hello", "images": [str(image)], "profile": "test",
    })
    assert res.status_code == 409


def test_advertisement_builds_tts_and_slideshow_then_reuses_voice(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, ads = _patch_ad(monkeypatch, tmp_path, root)
    image = images / "a.png"
    image.write_text("x")
    calls: list[list[str]] = []
    _install_ad_runner(monkeypatch, calls)

    payload = {
        "text": "Découvrez notre offre exceptionnelle.",
        "engine": "kokoro", "voice": "ff_siwis", "language": "fr", "speed": 1.1,
        "images": [str(image)], "durations": [2.5],
        "aspect": "9:16", "fit": "crop", "fps": 30,
        "overlay_title": "Promo", "overlay_subtitle": "Ce soir",
        "overlay_position": "top-center", "overlay_font": "DejaVuSans",
        "overlay_size": "fit", "overlay_fg": "yellow", "overlay_bg": "black",
        "overlay_effect": "box", "overlay_style": "bold",
        "overlay_band_size": 10, "overlay_size_pct": 110,
        "overlay_offset_text": -8, "overlay_offset_band": 4,
        "output": "promo", "profile": "test",
    }
    response = _run_endpoint(lambda: plugin.advertisement(plugin.AdRequest(**payload)))
    assert response["voice_cached"] is False
    assert response["output"].endswith("promo.mp4")
    assert len(calls) == 2
    tts_cmd, slide_cmd = calls
    assert tts_cmd[:3] == [plugin._sound(), "speak", "--file"]
    assert "--engine" in tts_cmd and "kokoro" in tts_cmd
    assert "--voice" in tts_cmd and "ff_siwis" in tts_cmd
    assert "--language" in tts_cmd and "fr" in tts_cmd
    assert "--speed" in tts_cmd and "1.1" in tts_cmd
    assert slide_cmd[0] == "video" or slide_cmd[0].endswith("video")
    assert slide_cmd[1] == "slideshow"
    assert "--audio" in slide_cmd
    assert "--aspect" in slide_cmd and "9:16" in slide_cmd
    assert "--fit" in slide_cmd and "crop" in slide_cmd
    assert "--durations" in slide_cmd and "2.5" in slide_cmd
    for flag, value in [
        ("--overlay-title", "Promo"), ("--overlay-subtitle", "Ce soir"),
        ("--overlay-position", "top-center"), ("--overlay-effect", "box"),
        ("--overlay-style", "bold"), ("--overlay-band-size", "10"),
        ("--overlay-size-pct", "110"), ("--overlay-offset-text", "-8"),
        ("--overlay-offset-band", "4"),
    ]:
        assert flag in slide_cmd
        assert slide_cmd[slide_cmd.index(flag) + 1] == value

    job = plugin._jobs[response["job_id"]]
    assert job.kind == "advertisement"
    assert job.status == "done"
    assert job.steps[0].status == "done"
    assert job.steps[1].status == "done"
    out_path = response["output"]
    assert Path(out_path).is_file()
    assert job.files["ad"] == out_path
    assert job.files["ad_voice"].endswith(".wav")

    state = _client().get("/api/video_lab/ad/state", params={"profile": "test"}).json()
    assert state["draft"]["last_output"] == out_path
    assert state["last_output_exists"] is True

    # Same text + voice settings only changed aspect/fit -> TTS is reused.
    second_payload = dict(payload, aspect="16:9", output="promo2")
    second = _run_endpoint(lambda: plugin.advertisement(plugin.AdRequest(**second_payload)))
    assert second["voice_cached"] is True
    assert len(calls) == 3  # only the slideshow command ran
    assert calls[2][1] == "slideshow"
    second_job = plugin._jobs[second["job_id"]]
    assert second_job.steps[0].status == "skipped"
    assert second_job.steps[1].status == "done"


def test_advertisement_failure_is_saved_in_draft(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    images, _ads = _patch_ad(monkeypatch, tmp_path, root)
    image = images / "a.png"
    image.write_text("x")

    async def failing_run_step(job, step, cmd, timeout=None):
        return 1

    monkeypatch.setattr(plugin, "_run_step", failing_run_step)
    response = _run_endpoint(lambda: plugin.advertisement(plugin.AdRequest(
        text="hello", images=[str(image)], profile="test",
    )))
    job = plugin._jobs[response["job_id"]]
    assert job.status == "error"
    state = _client().get("/api/video_lab/ad/state", params={"profile": "test"}).json()
    assert "failed" in state["draft"]["last_error"].lower()
    assert state["draft"]["text"] == "hello"
    assert state["draft"]["images"] == [str(image)]


def test_config_can_save_ad_images_folder_alongside_background(tmp_path, monkeypatch):
    import yaml

    root = tmp_path / "videos"
    root.mkdir()
    _patch_common(monkeypatch, root)
    config_path = tmp_path / "webux" / "config.yaml"
    config_path.parent.mkdir()
    config_path.write_text("video_lab: {background_path: /tmp/bg}\n", encoding="utf-8")
    monkeypatch.setattr(plugin, "_webux_shared_config_path", lambda: config_path)

    res = _client().post("/api/video_lab/config", json={
        "ad_images_path": str(tmp_path / "images"),
    })
    assert res.status_code == 200
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert data["video_lab"]["background_path"] == "/tmp/bg"
    assert data["video_lab"]["ad_images_path"] == str(tmp_path / "images")
    assert res.json()["ad_images_path"] == str(tmp_path / "images")


def test_frontend_has_tabs_and_advertisement_builder():
    html = (Path(__file__).parent.parent / "webux" / "video_lab" / "frontend.html").read_text(encoding="utf-8")
    for tab in ("process", "merge", "podcast", "ad"):
        assert f'data-tab="{tab}"' in html
        assert f'id="tab-{tab}"' in html
    for element_id in (
        "adText", "adEngine", "adImagePick",
        "adImagesQueue", "adOverlayTitle", "adAspect", "adFit",
        "adOutput", "adBuildBtn", "adVideo", "cfgAdImagesPath",
    ):
        assert f'id="{element_id}"' in html
    assert "/advertisement" in html
    assert "/ad/state" in html and "/ad/draft" in html
