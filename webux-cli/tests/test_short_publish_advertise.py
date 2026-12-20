"""Profile-configured ad videos and the "Advertise" control.

The profile config lists ad video paths and remembers the selected path and
placement. The per-video "Advertise" checkbox exposes that choice, adds the
selected clip in the requested order (ad first, or before the signature) and
prepends the profile's ad message exactly once to the description/comment.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))

import webux.short_publish.register as short_reg
from webux.short_publish import pipeline
from webux.short_publish import pool as sp_pool
from webux.short_publish import utils as sp_utils
from webux.short_publish.models import STEP_NAMES, Job, Step
from webux.short_publish.pipeline import _pinned_comment_cfg, compose_description

ROOT = Path(__file__).parent.parent
HTML = (ROOT / "webux" / "short_publish" / "frontend.html").read_text(encoding="utf-8")

AD = "AD MESSAGE"


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(short_reg.router)
    return TestClient(app)


def _job(source: str = "/tmp/clip.mp4", **overrides) -> Job:
    values = dict(
        job_id="job",
        source=source,
        prompt_title="t",
        prompt_summary="s",
        do_remove_silence=False,
        do_burn_subtitles=False,
        language="fr",
        model="medium",
        privacy="unlisted",
        steps=[Step(name=n) for n in STEP_NAMES],
    )
    values.update(overrides)
    return Job(**values)


async def _fake_run_job_safely(coro, job):
    coro.close()


def _isolate_pool(monkeypatch):
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    monkeypatch.setattr(sp_pool, "_save_pool_to_disk", lambda: None)
    monkeypatch.setattr(sp_pool, "start_pool", lambda: None)
    monkeypatch.setattr(sp_pool, "_get_video_duration_cli_sync", lambda p: 10.0)
    monkeypatch.setattr(sp_pool, "_load_meta", lambda s: {})


# ── Duplicate ad text fix ────────────────────────────────────────────────────


def test_compose_description_strips_duplicate_ad_text_everywhere():
    desc = compose_description(
        AD,
        f"{AD}\n\nPREFIX",
        ["https://example.com"],
        f"{AD}\n\nBODY",
        f"{AD}\n\nSIGNATURE",
    )

    assert desc == (
        f"{AD}\n\nPREFIX\n\n"
        "Sources:\n- https://example.com\n\n"
        "BODY\n\nSIGNATURE"
    )
    assert desc.count(AD) == 1


def test_pinned_comment_strips_duplicate_ad_text_without_mutating_config():
    pub_cfg = {
        "short_pub_message": AD,
        "signature": f"{AD}\n\nSIGNATURE",
        "short_pinned_comment_text": f"{AD}\n\nCOMMENT",
    }
    job = _job(do_add_pub=True, do_pinned_comment=True, pinned_comment_text="")

    enabled, text = _pinned_comment_cfg(job, pub_cfg)

    assert enabled is True
    assert text == f"{AD}\n\nCOMMENT"
    assert text.count(AD) == 1
    assert pub_cfg["signature"] == f"{AD}\n\nSIGNATURE"
    assert pub_cfg["short_pinned_comment_text"] == f"{AD}\n\nCOMMENT"


# ── Config API and persisted ad choice ───────────────────────────────────────


def test_config_round_trips_ad_videos_and_choice(monkeypatch):
    stored: dict = {}

    def load(profile=None):
        return dict(stored)

    def save(pub, profile=None):
        stored.clear()
        stored.update(pub)

    monkeypatch.setattr(short_reg, "_load_publish_cfg", load)
    monkeypatch.setattr(short_reg, "_save_publish_cfg", save)

    with _client() as client:
        r = client.post("/config?profile=p1", json={
            "short_pub_message": " ad text ",
            "short_ad_videos": [" /ads/a.mp4 ", "/ads/b.mp4", "/ads/a.mp4", ""],
            "short_ad_video": "/ads/b.mp4",
            "short_ad_placement": "before_signature",
            "short_advertise_enabled": True,
        })
        assert r.status_code == 200, r.text
        assert stored["short_ad_videos"] == ["/ads/a.mp4", "/ads/b.mp4"]
        assert stored["short_ad_video"] == "/ads/b.mp4"
        assert stored["short_ad_placement"] == "before_signature"
        assert stored["short_advertise_enabled"] is True

        got = client.get("/config?profile=p1").json()
        assert got["short_ad_videos"] == ["/ads/a.mp4", "/ads/b.mp4"]
        assert got["short_ad_video"] == "/ads/b.mp4"
        assert got["short_ad_placement"] == "before_signature"
        assert got["short_advertise_enabled"] is True

        r = client.post("/ad-choice?profile=p1", json={
            "ad_video": "/ads/a.mp4", "ad_placement": "first",
            "advertise": False,
        })
        assert r.status_code == 200, r.text
        assert stored["short_ad_video"] == "/ads/a.mp4"
        assert stored["short_ad_placement"] == "first"
        assert stored["short_advertise_enabled"] is False
        assert r.json()["short_advertise_enabled"] is False

        # A removed selection falls back to the first configured ad.
        r = client.post("/config?profile=p1", json={
            "short_ad_videos": ["/ads/c.mp4", "/ads/a.mp4"],
            "short_ad_video": "/ads/removed.mp4",
        })
        assert r.status_code == 200, r.text
        assert stored["short_ad_video"] == "/ads/c.mp4"

        assert client.post("/ad-choice?profile=p1", json={
            "ad_video": "/ads/a.mp4", "ad_placement": "nope",
        }).status_code == 400


def test_start_and_pool_snapshot_profile_ad_choice(monkeypatch, tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_text("a")
    b.write_text("b")
    cfg = {
        "short_ad_videos": [str(a), str(b)],
        "short_ad_video": str(b),
        "short_ad_placement": "before_signature",
    }
    monkeypatch.setattr(short_reg, "_load_publish_cfg", lambda profile=None: cfg)
    monkeypatch.setattr(short_reg, "_load_meta", lambda s: {})
    monkeypatch.setattr(short_reg, "_jobs", {})
    monkeypatch.setattr(short_reg, "_run_job_safely", _fake_run_job_safely)

    with _client() as client:
        r = client.post("/start", json={
            "source": str(video), "prompt_title": "t", "prompt_summary": "s",
            "do_add_pub": True,
        })
        assert r.status_code == 200, r.text
        job = short_reg._jobs[r.json()["job_id"]]
        assert (job.ad_video, job.ad_placement) == (str(b), "before_signature")

        r = client.post("/start", json={
            "source": str(video), "prompt_title": "t", "prompt_summary": "s",
            "do_add_pub": True, "ad_video": str(a), "ad_placement": "first",
        })
        job = short_reg._jobs[r.json()["job_id"]]
        assert (job.ad_video, job.ad_placement) == (str(a), "first")

    _isolate_pool(monkeypatch)
    monkeypatch.setattr(sp_pool, "_load_publish_cfg", lambda profile=None: cfg)
    assert sp_pool.add_to_pool(
        str(video), profile="p", do_add_pub=True, ad_video=str(a),
        ad_placement="before_signature",
    )
    item = sp_pool._pool[0]
    assert (item.ad_video, item.ad_placement) == (str(a), "before_signature")
    state_item = sp_pool.get_pool_state()["items"][0]
    assert state_item["ad_video"] == str(a)
    assert state_item["ad_placement"] == "before_signature"


def test_meta_resume_and_creator_carry_ad_choice(tmp_path, monkeypatch):
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    ad = tmp_path / "ad.mp4"
    ad.write_text("ad")
    job = _job(
        source=str(video), do_add_pub=True, ad_video=str(ad),
        ad_placement="before_signature",
    )
    sp_utils._save_meta(job)
    saved = json.loads((tmp_path / "clip-meta.json").read_text(encoding="utf-8"))
    assert saved["ad_video"] == str(ad)
    assert saved["ad_placement"] == "before_signature"

    transcript = tmp_path / "clip_transcript.txt"
    transcript.write_text("hello")
    ass = tmp_path / "clip.ass"
    ass.write_text("[Events]")
    cfg = {
        "short_ad_videos": [str(ad)],
        "short_ad_video": str(ad),
        "short_ad_placement": "before_signature",
    }
    meta = {
        "do_add_pub": True,
        "ad_video": str(ad),
        "ad_placement": "before_signature",
        "description_prefix": "PREFIX",
        "source_urls": ["https://example.com"],
        "description_raw": "RAW",
        "files": {"transcript": str(ass), "transcript_txt": str(transcript)},
    }
    monkeypatch.setattr(short_reg, "_load_meta", lambda s: meta)
    monkeypatch.setattr(short_reg, "_load_publish_cfg", lambda profile=None: cfg)
    monkeypatch.setattr(short_reg, "_jobs", {})
    monkeypatch.setattr(short_reg, "_run_job_safely", _fake_run_job_safely)

    with _client() as client:
        r = client.post("/resume", json={
            "source": str(video), "prompt_title": "t", "prompt_summary": "s",
            "from_step": 3, "profile": "p",
        })
    assert r.status_code == 200, r.text
    resumed = short_reg._jobs[r.json()["job_id"]]
    assert resumed.do_add_pub is True
    assert resumed.ad_video == str(ad)
    assert resumed.ad_placement == "before_signature"
    assert resumed.description_raw == "RAW"
    assert resumed.description_prefix == "PREFIX"
    assert resumed.source_urls == ["https://example.com"]

    created = short_reg._create_publish_job(
        str(video), profile="p", do_add_pub=True,
        ad_video=str(ad), ad_placement="before_signature",
    )
    assert created.ad_video == str(ad)
    assert created.ad_placement == "before_signature"


# ── Pipeline: concat order, gating, idempotency, duration ────────────────────


class _FakeStream:
    def __init__(self, lines: list[bytes]):
        self.lines = list(lines)

    async def readline(self):
        return self.lines.pop(0) if self.lines else b""


class _FakeProc:
    returncode = 0

    def __init__(self, body: bytes = b"BODY"):
        self.stdout = _FakeStream([body + b"\n"])
        self.stderr = _FakeStream([])

    async def wait(self):
        return 0


def _run_step3(monkeypatch, tmp_path, *, with_sig: bool, placement: str,
               advertise: bool = True, ad_path: Path | None = None,
               pre_files: dict | None = None, content: Path | None = None):
    content = content or (tmp_path / "clip.mp4")
    if not content.exists():
        content.write_text("content")
    ad = ad_path or (tmp_path / "ad.mp4")
    sig = tmp_path / "sig.mp4"
    if ad_path is None:
        ad.write_text("ad")
    sig.write_text("sig")
    cfg = {
        "video_source_path": str(tmp_path),
        "short_pub_message": AD,
        "signature": "SIGNATURE",
        "signature_video_path": str(sig),
        "short_ad_videos": [str(ad)],
        "short_ad_video": str(ad),
        "short_ad_placement": placement,
    }
    job = _job(
        source=str(content),
        profile="p",
        do_add_pub=advertise,
        do_add_signature=with_sig,
        ad_video=str(ad),
        ad_placement=placement,
        title_override="Title",
        transcript_text="hello",
        prompt_check="",
        use_modal=False,
        skip_upload=True,
        files=dict(pre_files or {}),
    )
    cmds: list[tuple[str, ...]] = []

    async def fake_tracked(job_, step, *cmd):
        cmds.append(cmd)
        return False

    async def fake_subprocess(*args, **kwargs):
        return _FakeProc()

    async def fake_duration(path):
        return 10.0

    monkeypatch.setattr(pipeline, "_load_publish_cfg", lambda profile=None: cfg)
    monkeypatch.setattr(pipeline, "_run_tracked", fake_tracked)
    monkeypatch.setattr(pipeline, "_save_meta", lambda job_: None)
    monkeypatch.setattr(pipeline, "_get_video_duration", fake_duration)
    monkeypatch.setattr(pipeline, "set_item_trimmed_duration", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "set_item_upload_duration", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.asyncio, "create_subprocess_exec", fake_subprocess)

    asyncio.run(pipeline._run_llm_and_upload(
        job, str(tmp_path / "transcript.txt"), str(content), from_step=3,
    ))
    return job, cmds


@pytest.mark.parametrize("placement,with_sig,expected", [
    ("first", True, ["ad.mp4", "no_signature_Title.mp4", "sig.mp4"]),
    ("first", False, ["ad.mp4", "no_signature_Title.mp4"]),
    ("before_signature", True, ["no_signature_Title.mp4", "ad.mp4", "sig.mp4"]),
    ("before_signature", False, ["no_signature_Title.mp4", "ad.mp4"]),
])
def test_step3_concats_ad_in_selected_order(monkeypatch, tmp_path, placement, with_sig, expected):
    job, cmds = _run_step3(monkeypatch, tmp_path, with_sig=with_sig, placement=placement)

    concat_cmds = [c for c in cmds if len(c) > 1 and c[1] == "concat"]
    assert len(concat_cmds) == 1
    cmd = concat_cmds[0]
    inputs = cmd[2:cmd.index("-o")]
    assert [Path(p).name for p in inputs] == expected
    assert "--modal" not in cmd
    assert job.files["ad_appended"] == "1"
    assert job.files.get("signature_appended") == ("1" if with_sig else None)
    assert job.description.count(AD) == 1
    assert job.description.startswith(AD)


def test_step3_advertise_off_skips_ad_and_copy(monkeypatch, tmp_path):
    job, cmds = _run_step3(
        monkeypatch, tmp_path, with_sig=True, placement="first", advertise=False,
    )

    concat_cmds = [c for c in cmds if len(c) > 1 and c[1] == "concat"]
    assert len(concat_cmds) == 1
    cmd = concat_cmds[0]
    inputs = cmd[2:cmd.index("-o")]
    assert [Path(p).name for p in inputs] == ["no_signature_Title.mp4", "sig.mp4"]
    assert AD not in job.description
    assert "ad_appended" not in job.files


def test_step3_missing_selected_ad_fails_loudly(monkeypatch, tmp_path):
    missing = tmp_path / "missing.mp4"
    job, cmds = _run_step3(
        monkeypatch, tmp_path, with_sig=False, placement="first", ad_path=missing,
    )

    assert job.status == "error"
    assert job.steps[3].status == "error"
    assert "Ad video not found" in job.steps[3].output
    assert not any(len(c) > 1 and c[1] == "concat" for c in cmds)


def test_step3_retry_with_flags_does_not_concat_again(monkeypatch, tmp_path):
    existing = tmp_path / "Title.mp4"
    existing.write_text("already done")
    job, cmds = _run_step3(
        monkeypatch, tmp_path, with_sig=True, placement="first",
        content=existing,
        pre_files={
            "final_video": str(existing), "ad_appended": "1",
            "signature_appended": "1",
        },
    )

    assert not any(len(c) > 1 and c[1] == "concat" for c in cmds)
    assert job.files["final_video"] == str(existing)
    assert job.files["ad_appended"] == "1"
    assert job.files["signature_appended"] == "1"


def test_step0_limit_subtracts_ad_and_signature(monkeypatch, tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_text("x")
    ad = tmp_path / "ad.mp4"
    ad.write_text("ad")
    sig = tmp_path / "sig.mp4"
    sig.write_text("sig")
    cfg = {
        "video_source_path": str(tmp_path),
        "signature_video_path": str(sig),
        "short_ad_videos": [str(ad)],
        "short_ad_video": str(ad),
        "short_pub_message": AD,
    }
    job = _job(
        source=str(source), do_remove_silence=True, do_burn_subtitles=True,
        do_add_signature=True, do_add_pub=True, ad_video=str(ad),
        ad_placement="first", use_modal=False,
    )
    cmds: list[tuple[str, ...]] = []

    async def fake_tracked(job_, step, *cmd):
        cmds.append(cmd)
        return False

    async def fake_duration(path):
        if Path(path).name in {"ad.mp4", "sig.mp4"}:
            return 3.0
        return 176.0

    monkeypatch.setattr(pipeline, "_load_publish_cfg", lambda profile=None: cfg)
    monkeypatch.setattr(pipeline, "_run_tracked", fake_tracked)
    monkeypatch.setattr(pipeline, "_save_meta", lambda job_: None)
    monkeypatch.setattr(pipeline, "_get_video_duration", fake_duration)
    monkeypatch.setattr(pipeline, "set_item_upload_duration", lambda *a, **k: None)

    asyncio.run(pipeline._run_pipeline_core(job, 0))

    assert job.status == "error"
    assert job.upload_duration_seconds == 176.0
    assert "2:54" in job.steps[0].output
    assert "signature + ad" in job.steps[0].output
    assert not any(len(c) > 1 and c[1] == "extract-transcript" for c in cmds)


# ── Frontend contract ────────────────────────────────────────────────────────


def test_run_form_advertise_gates_the_ad_selector():
    assert "Add publicity" not in HTML
    assert "Add publicity" not in HTML.lower()
    assert 'id="cfgAdVideos"' in HTML
    assert 'id="addPub"' in HTML
    assert ">Advertise</label>" in HTML
    assert 'id="adChoiceRow"' in HTML
    assert 'id="adVideo"' in HTML
    assert 'id="adPlacement"' in HTML
    assert 'value="first"' in HTML
    assert 'value="before_signature"' in HTML
    assert "row.style.display = cb.checked ? 'flex' : 'none'" in HTML
    assert "async function saveAdChoice()" in HTML
    assert "/api/short_publish/ad-choice" in HTML
    assert "short_ad_videos" in HTML
    assert "short_advertise_enabled" in HTML
    assert "cb.checked = !!c.short_advertise_enabled" in HTML
    assert "advertise: !!(document.getElementById('addPub') || {}).checked" in HTML
    # The checkbox is profile-scoped in config, never a global UI blob.
    assert "'addPub'" not in HTML.split("const UI_STATE_IDS = [")[1].split("];")[0]
