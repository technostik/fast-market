"""Tests for the YouTube Shorts 3-minute length check that must account for the
appended signature video length."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from webux.short_publish.models import STEP_NAMES, Job, Step
from webux.short_publish import pipeline
from webux.short_publish.utils import _effective_limit_seconds, SHORTS_MAX_SECONDS


def test_effective_limit_equals_max_when_no_signature():
    assert _effective_limit_seconds(0.0) == SHORTS_MAX_SECONDS
    assert _effective_limit_seconds() == SHORTS_MAX_SECONDS


def test_effective_limit_subtracts_signature():
    sig = 4.0
    assert _effective_limit_seconds(sig) == SHORTS_MAX_SECONDS - sig


def test_effective_limit_ignores_negative_signature():
    assert _effective_limit_seconds(-5.0) == SHORTS_MAX_SECONDS


def test_overshoot_detected_when_signature_pushes_over_limit():
    # 2:59 source + 4s signature => 3:03 final, must be rejected.
    source_duration = 179.0
    sig_duration = 4.0
    assert source_duration > _effective_limit_seconds(sig_duration)


def test_safe_video_accepted_when_signature_fits():
    # 2:55 source + 4s signature => 2:59 final, must be accepted.
    source_duration = 175.0
    sig_duration = 4.0
    assert source_duration <= _effective_limit_seconds(sig_duration)


def test_pipeline_stops_and_records_video_length_when_over_3min(tmp_path, monkeypatch):
    """Silence removal over 3:00 must stop the pipeline and expose the clip length."""
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"not-a-real-video")
    job = Job(
        job_id="j",
        source=str(source),
        prompt_title="t",
        prompt_summary="s",
        do_remove_silence=True,
        do_burn_subtitles=True,
        language="fr",
        model="medium",
        privacy="unlisted",
        do_add_signature=False,
        do_charisma=False,
        steps=[Step(name=n) for n in STEP_NAMES],
    )
    cmds: list[tuple[str, ...]] = []

    async def fake_tracked(job_, step, *cmd):
        cmds.append(cmd)
        return False

    async def fake_duration(_path):
        return 200.0

    monkeypatch.setattr(pipeline, "_load_publish_cfg", lambda profile=None: {})
    monkeypatch.setattr(pipeline, "_run_tracked", fake_tracked)
    monkeypatch.setattr(pipeline, "_save_meta", lambda job_: None)
    monkeypatch.setattr(pipeline, "_get_video_duration", fake_duration)
    monkeypatch.setattr(pipeline, "set_item_upload_duration", lambda *a, **k: None)

    asyncio.run(pipeline._run_pipeline_core(job, 0))

    assert job.status == "error"
    assert job.upload_duration_seconds == 200.0
    assert "3:20" in job.steps[0].output
    assert "Not a Short" in job.steps[0].output
    assert any(len(c) > 1 and c[1] == "remove-silence" for c in cmds)
    assert not any(len(c) > 1 and c[1] == "extract-transcript" for c in cmds)


def test_boundary_at_exactly_limit():
    sig_duration = 4.0
    source_duration = SHORTS_MAX_SECONDS - sig_duration  # 176s -> final 180s
    # Strictly over the limit fails; exactly at the limit is allowed.
    assert source_duration <= _effective_limit_seconds(sig_duration)
    assert (source_duration + 0.1) > _effective_limit_seconds(sig_duration)
