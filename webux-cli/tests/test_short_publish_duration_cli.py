"""Tests for duration display support: `video duration` CLI helper and pool
duration_seconds exposure."""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from webux.short_publish import utils as sp_utils
from webux.short_publish import pool as sp_pool


def _reset_cache():
    sp_utils._duration_cache.clear()


def _fake_run(seconds: float):
    def fake(cmd, **kwargs):
        class R:
            stdout = f"{seconds}\n"
            stderr = ""
            returncode = 0
        return R()
    return fake


def test_duration_cli_helper_parses_output(tmp_path):
    _reset_cache()
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    with patch.object(sp_utils.subprocess, "run", side_effect=_fake_run(83.0)):
        assert sp_utils._get_video_duration_cli_sync(str(video)) == 83.0


def test_duration_cli_helper_caches_by_mtime(tmp_path):
    _reset_cache()
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    with patch.object(sp_utils.subprocess, "run", side_effect=_fake_run(10.0)) as run_mock:
        assert sp_utils._get_video_duration_cli_sync(str(video)) == 10.0
        assert sp_utils._get_video_duration_cli_sync(str(video)) == 10.0
        assert run_mock.call_count == 1
    # Touching the file invalidates the cache
    video.write_text("y")
    with patch.object(sp_utils.subprocess, "run", side_effect=_fake_run(20.0)) as run_mock:
        assert sp_utils._get_video_duration_cli_sync(str(video)) == 20.0
        assert run_mock.call_count == 1


def test_duration_cli_helper_returns_zero_on_bad_output(tmp_path):
    _reset_cache()
    video = tmp_path / "clip.mp4"
    video.write_text("x")

    def bad_run(cmd, **kwargs):
        class R:
            stdout = "not-a-number\n"
            stderr = "boom"
            returncode = 1
        return R()

    with patch.object(sp_utils.subprocess, "run", side_effect=bad_run):
        assert sp_utils._get_video_duration_cli_sync(str(video)) == 0.0


def test_pool_state_includes_duration(tmp_path, monkeypatch):
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    item = sp_pool.PoolItem(source=str(tmp_path / "a.mp4"), status="finished",
                            duration_seconds=42.0)
    sp_pool._pool.append(item)
    state = sp_pool.get_pool_state()
    assert state["items"][0]["duration_seconds"] == 42.0


def test_pool_state_lazy_computes_missing_duration(tmp_path, monkeypatch):
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    item = sp_pool.PoolItem(source=str(tmp_path / "b.mp4"), status="queued")
    sp_pool._pool.append(item)
    with patch.object(sp_pool, "_get_video_duration_cli_sync", return_value=77.5):
        state = sp_pool.get_pool_state()
    assert state["items"][0]["duration_seconds"] == 77.5


def test_set_item_upload_duration_stores_processed_length(tmp_path, monkeypatch):
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    monkeypatch.setattr(sp_pool, "_save_pool_to_disk", lambda: None)
    src = tmp_path / "clip.mp4"
    src.write_text("x")
    item = sp_pool.PoolItem(source=str(src.resolve()), status="processing",
                            duration_seconds=999.0)
    sp_pool._pool.append(item)
    sp_pool.set_item_upload_duration(str(src), 41.0)
    assert item.upload_duration_seconds == 41.0
    state = sp_pool.get_pool_state()
    assert state["items"][0]["upload_duration_seconds"] == 41.0
    # Source length stays on duration_seconds; the processed length is separate.
    assert state["items"][0]["duration_seconds"] == 999.0


def test_pool_state_prefers_live_job_processed_duration(tmp_path, monkeypatch):
    # Import register first: its module import reloads the pool from disk.
    import webux.short_publish.register as sp_register
    from webux.short_publish.models import Job, Step, STEP_NAMES

    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    src = str((tmp_path / "clip.mp4").resolve())
    item = sp_pool.PoolItem(source=src, status="processing", job_id="j1",
                            duration_seconds=999.0)
    sp_pool._pool.append(item)

    job = Job(
        job_id="j1", source=src, prompt_title="t", prompt_summary="s",
        do_remove_silence=True, do_burn_subtitles=True, language="fr",
        model="medium", privacy="unlisted",
        steps=[Step(name=n) for n in STEP_NAMES],
        upload_duration_seconds=55.0,
    )
    sp_register._jobs["j1"] = job
    state = sp_pool.get_pool_state()
    assert state["items"][0]["upload_duration_seconds"] == 55.0
    assert state["items"][0]["job"]["upload_duration_seconds"] == 55.0


def test_save_meta_persists_processed_duration(tmp_path, monkeypatch):
    from webux.short_publish.models import Job, Step, STEP_NAMES
    from webux.short_publish import utils as sp_utils

    src = tmp_path / "clip.mp4"
    src.write_text("x")
    job = Job(
        job_id="j1", source=str(src), prompt_title="t", prompt_summary="s",
        do_remove_silence=True, do_burn_subtitles=True, language="fr",
        model="medium", privacy="unlisted",
        steps=[Step(name=n) for n in STEP_NAMES],
        upload_duration_seconds=88.0,
    )
    sp_utils._save_meta(job)
    meta = sp_utils._load_meta(str(src))
    assert meta["upload_duration_seconds"] == 88.0


def test_pipeline_imports_job_env():
    from webux.short_publish import pipeline as sp_pipeline

    assert sp_pipeline._job_env is sp_utils._job_env


def test_record_processed_duration_probes_given_path_not_source(tmp_path, monkeypatch):
    import asyncio
    from webux.short_publish.models import Job, Step, STEP_NAMES
    from webux.short_publish import pipeline as sp_pipeline

    src = tmp_path / "source.mp4"
    processed = tmp_path / "Renamed Title.mp4"
    src.write_text("x")
    processed.write_text("y")
    job = Job(
        job_id="j1", source=str(src), prompt_title="t", prompt_summary="s",
        do_remove_silence=True, do_burn_subtitles=True, language="fr",
        model="medium", privacy="unlisted",
        steps=[Step(name=n) for n in STEP_NAMES],
    )
    probed = []

    async def fake_cli(path):
        probed.append(path)
        return 63.0

    monkeypatch.setattr(sp_pipeline, "_get_video_duration", fake_cli)
    monkeypatch.setattr(sp_pipeline, "_get_video_duration_cli", fake_cli)
    monkeypatch.setattr(sp_pipeline, "set_item_upload_duration", lambda *a, **k: None)
    seconds = asyncio.run(sp_pipeline._record_processed_duration(job, str(processed)))
    assert seconds == 63.0
    assert job.upload_duration_seconds == 63.0
    assert probed == [str(processed)]


def test_save_meta_persists_trimmed_duration(tmp_path):
    from webux.short_publish.models import Job, Step, STEP_NAMES

    src = tmp_path / "clip.mp4"
    src.write_text("x")
    job = Job(
        job_id="j1", source=str(src), prompt_title="t", prompt_summary="s",
        do_remove_silence=True, do_burn_subtitles=True, language="fr",
        model="medium", privacy="unlisted",
        steps=[Step(name=n) for n in STEP_NAMES],
        upload_duration_seconds=90.0,
        trimmed_duration_seconds=72.0,
    )
    sp_utils._save_meta(job)
    meta = sp_utils._load_meta(str(src))
    assert meta["trimmed_duration_seconds"] == 72.0

    # A later job that has not measured the clip must not erase the stored length.
    later = Job(
        job_id="j2", source=str(src), prompt_title="t", prompt_summary="s",
        do_remove_silence=True, do_burn_subtitles=True, language="fr",
        model="medium", privacy="unlisted",
        steps=[Step(name=n) for n in STEP_NAMES],
    )
    sp_utils._save_meta(later)
    assert sp_utils._load_meta(str(src))["trimmed_duration_seconds"] == 72.0


def test_set_item_trimmed_duration_stores_pre_signature_length(tmp_path, monkeypatch):
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    monkeypatch.setattr(sp_pool, "_save_pool_to_disk", lambda: None)
    src = tmp_path / "clip.mp4"
    src.write_text("x")
    item = sp_pool.PoolItem(source=str(src.resolve()), status="finished",
                            upload_duration_seconds=90.0)
    sp_pool._pool.append(item)
    sp_pool.set_item_trimmed_duration(str(src), 72.0)
    assert item.trimmed_duration_seconds == 72.0
    state = sp_pool.get_pool_state()
    assert state["items"][0]["trimmed_duration_seconds"] == 72.0
    assert state["items"][0]["upload_duration_seconds"] == 90.0


def test_ensure_trimmed_duration_prefers_no_signature_file(tmp_path, monkeypatch):
    import asyncio
    from webux.short_publish.models import Job, Step, STEP_NAMES
    from webux.short_publish import pipeline as sp_pipeline

    src = tmp_path / "source.mp4"
    content = tmp_path / "no_signature_Title.mp4"
    uploaded = tmp_path / "Title.mp4"
    src.write_text("x")
    content.write_text("y")
    uploaded.write_text("z")
    job = Job(
        job_id="j1", source=str(src), prompt_title="t", prompt_summary="s",
        do_remove_silence=True, do_burn_subtitles=True, language="fr",
        model="medium", privacy="unlisted",
        steps=[Step(name=n) for n in STEP_NAMES],
        files={"no_signature": str(content), "final_video": str(uploaded), "signature_appended": "1"},
    )
    probed = []

    async def fake_duration(path):
        probed.append(path)
        return 72.0 if Path(path).name.startswith("no_signature_") else 90.0

    monkeypatch.setattr(sp_pipeline, "_get_video_duration", fake_duration)
    monkeypatch.setattr(sp_pipeline, "set_item_trimmed_duration", lambda *a, **k: None)
    asyncio.run(sp_pipeline._ensure_trimmed_duration(job, str(uploaded)))
    assert probed == [str(content)]
    assert job.trimmed_duration_seconds == 72.0


def test_ensure_trimmed_duration_skips_upload_file_when_outro_appended(tmp_path, monkeypatch):
    import asyncio
    from webux.short_publish.models import Job, Step, STEP_NAMES
    from webux.short_publish import pipeline as sp_pipeline

    src = tmp_path / "source.mp4"
    uploaded = tmp_path / "Title.mp4"
    src.write_text("x")
    uploaded.write_text("z")
    job = Job(
        job_id="j1", source=str(src), prompt_title="t", prompt_summary="s",
        do_remove_silence=True, do_burn_subtitles=True, language="fr",
        model="medium", privacy="unlisted",
        steps=[Step(name=n) for n in STEP_NAMES],
        files={"final_video": str(uploaded), "signature_appended": "1"},
    )
    probed = []

    async def fake_duration(path):
        probed.append(path)
        return 90.0

    monkeypatch.setattr(sp_pipeline, "_get_video_duration", fake_duration)
    monkeypatch.setattr(sp_pipeline, "set_item_trimmed_duration", lambda *a, **k: None)
    asyncio.run(sp_pipeline._ensure_trimmed_duration(job, str(uploaded)))
    assert probed == []
    assert job.trimmed_duration_seconds is None


def test_pool_state_backfills_trimmed_duration_from_meta(tmp_path, monkeypatch):
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    saved = []
    monkeypatch.setattr(sp_pool, "_save_pool_to_disk", lambda: saved.append(1))
    src = tmp_path / "clip.mp4"
    src.write_text("x")
    meta = {
        "trimmed_duration_seconds": 61.5,
        "files": {"signature_appended": "1"},
    }
    (tmp_path / "clip-meta.json").write_text(__import__("json").dumps(meta), encoding="utf-8")
    item = sp_pool.PoolItem(
        source=str(src), status="finished", upload_duration_seconds=80.0,
        duration_seconds=100.0,
    )
    sp_pool._pool.append(item)
    state = sp_pool.get_pool_state()
    assert state["items"][0]["trimmed_duration_seconds"] == 61.5
    assert item.trimmed_duration_seconds == 61.5
    assert saved


def test_review_info_reports_source_and_final_durations(tmp_path, monkeypatch):
    import asyncio
    import json
    import webux.short_publish.register as sp_register

    src = tmp_path / "clip.mp4"
    final = tmp_path / "Title.mp4"
    src.write_text("x")
    final.write_text("y")
    (tmp_path / "clip-meta.json").write_text(json.dumps({
        "title": "Title",
        "files": {"final_video": str(final)},
        "upload_duration_seconds": 80.0,
    }), encoding="utf-8")

    async def fake_duration(path):
        return 125.2 if path.endswith("clip.mp4") else 95.4

    monkeypatch.setattr(sp_register, "_get_video_duration_cli", fake_duration)
    monkeypatch.setattr(sp_pool, "find_pool_item", lambda source: None)
    data = asyncio.run(sp_register.review_info({"source": str(src)}))
    assert data["source_duration_seconds"] == 125.2
    assert data["final_duration_seconds"] == 95.4


def test_review_info_falls_back_to_stored_final_duration(tmp_path, monkeypatch):
    import asyncio
    import json
    import webux.short_publish.register as sp_register

    src = tmp_path / "clip.mp4"
    src.write_text("x")
    (tmp_path / "clip-meta.json").write_text(json.dumps({
        "title": "Title",
        "files": {"final_video": str(tmp_path / "gone.mp4")},
        "upload_duration_seconds": 88.0,
    }), encoding="utf-8")

    async def fake_duration(path):
        return 40.0

    monkeypatch.setattr(sp_register, "_get_video_duration_cli", fake_duration)
    monkeypatch.setattr(sp_pool, "find_pool_item", lambda source: None)
    data = asyncio.run(sp_register.review_info({"source": str(src)}))
    assert data["source_duration_seconds"] == 40.0
    assert data["final_duration_seconds"] == 88.0


def test_review_box_formats_durations_as_min_sec():
    html = (Path(__file__).parent.parent / "webux" / "short_publish" / "frontend.html").read_text(
        encoding="utf-8"
    )
    assert "function fmtMinSec" in html
    assert "min ${String(s).padStart(2, '0')} s" in html
    assert "source_duration_seconds" in html
    assert "final_duration_seconds" in html


def test_get_video_duration_uses_ffmpeg8_ffprobe_flags(monkeypatch):
    import asyncio
    import subprocess

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)

        class R:
            stdout = "88.7\n"
            returncode = 0

        return R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    seconds = asyncio.run(sp_utils._get_video_duration("/tmp/x.mp4"))
    assert seconds == 88.7
    assert "format=duration" in captured["cmd"]
    assert "default=noprint_wrappers=1:nokey=1" in captured["cmd"]
    assert "format/duration" not in captured["cmd"]


def test_pool_state_read_does_not_rewrite_pool_file(tmp_path, monkeypatch):
    saved = []
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    monkeypatch.setattr(sp_pool, "_save_pool_to_disk", lambda: saved.append(1))
    item = sp_pool.PoolItem(
        source=str(tmp_path / "a.mp4"), status="finished",
        upload_duration_seconds=152.0, duration_seconds=200.0,
    )
    sp_pool._pool.append(item)
    sp_pool.get_pool_state()
    assert saved == []


def test_recover_upload_duration_replaces_failed_zero_probe(tmp_path, monkeypatch):
    import json

    src = tmp_path / "clip.mp4"
    final = tmp_path / "Title.mp4"
    src.write_text("x")
    final.write_text("y")
    (tmp_path / "clip-meta.json").write_text(json.dumps({
        "upload_duration_seconds": 0.0,
        "trimmed_duration_seconds": 0.0,
        "files": {"final_video": str(final)},
    }), encoding="utf-8")
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    monkeypatch.setattr(sp_pool, "_save_pool_to_disk", lambda: None)
    monkeypatch.setattr(sp_pool, "_get_video_duration_cli_sync", lambda path: 88.7)
    item = sp_pool.PoolItem(
        source=str(src), status="finished",
        upload_duration_seconds=0.0, trimmed_duration_seconds=0.0,
        duration_seconds=292.4,
    )
    sp_pool._pool.append(item)
    state = sp_pool.get_pool_state()
    assert state["items"][0]["upload_duration_seconds"] == 88.7
    # Must not substitute the source length when the upload file can be probed.
    assert state["items"][0]["upload_duration_seconds"] != 292.4
    saved = json.loads((tmp_path / "clip-meta.json").read_text(encoding="utf-8"))
    assert saved["upload_duration_seconds"] == 88.7


def test_finished_row_shows_duration_after_studio_with_limit_mark():
    html = (Path(__file__).parent.parent / "webux" / "short_publish" / "frontend.html").read_text(
        encoding="utf-8"
    )
    studio = html.find("✏️ Edit in Studio")
    badge = html.find("poolDurationBadge(uploadDur)", studio)
    assert studio != -1 and badge != -1
    assert "secs <= SHORTS_MAX_SECONDS" in html
    assert "over 3:00" in html
    assert "const label = fmtDuration(secs);" in html
    assert "(!isDone && uploadDur != null)" in html


def test_finished_row_shows_trimmed_duration_not_video_label():
    html = (Path(__file__).parent.parent / "webux" / "short_publish" / "frontend.html").read_text(
        encoding="utf-8"
    )
    assert "⏱ video" not in html
