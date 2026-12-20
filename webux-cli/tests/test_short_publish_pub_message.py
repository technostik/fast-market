"""The profile's pub message (`short_pub_message`) is the first thing a viewer
sees — but only for items whose "Add publicity" box is checked.

The config defines the message (per profile), the item decides whether to use
it: checked, it opens both the description and the pinned comment, ahead of the
description prefix, the sources, the LLM body, the signature and the comment
text. Unchecked, the publish is byte-for-byte what it was before the field
existed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))

import webux.short_publish.register as short_reg
from webux.short_publish import pool as sp_pool
from webux.short_publish import utils as sp_utils
from webux.short_publish.models import STEP_NAMES, Job, Step
from webux.short_publish.pipeline import (
    _pinned_comment_cfg,
    compose_description,
    job_pub_message,
    pub_message,
)

PUB = "PUB MESSAGE"


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(short_reg.router)
    return TestClient(app)


def _job(**overrides) -> Job:
    values = dict(
        job_id="job",
        source="/tmp/clip.mp4",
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


# ── Description ───────────────────────────────────────────────────────────────


def test_pub_message_opens_the_description():
    desc = compose_description(PUB, "Prefix", ["https://a.example"], "BODY", "SIGNATURE")

    assert desc == f"{PUB}\n\nPrefix\n\nSources:\n- https://a.example\n\nBODY\n\nSIGNATURE"
    assert desc.startswith(PUB)


def test_description_without_pub_message_is_unchanged():
    assert compose_description("", "Prefix", [], "BODY", "SIGNATURE") == "Prefix\n\nBODY\n\nSIGNATURE"
    assert compose_description("   ", "Prefix", ["https://a.example"], "BODY", "SIGNATURE") == (
        "Prefix\n\nSources:\n- https://a.example\n\nBODY\n\nSIGNATURE"
    )


# ── The "Add publicity" gate ──────────────────────────────────────────────────


def test_pub_message_reads_the_configured_text():
    assert pub_message({"short_pub_message": "  padded  "}) == "padded"
    assert pub_message({}) == ""


def test_job_pub_message_gate():
    cfg = {"short_pub_message": PUB}

    assert job_pub_message(_job(do_add_pub=True), cfg) == PUB
    # The config holds the message; the item decides whether it is used.
    assert job_pub_message(_job(do_add_pub=False), cfg) == ""
    assert job_pub_message(_job(), cfg) == ""


# ── Pinned comment ────────────────────────────────────────────────────────────


def test_pinned_comment_starts_with_the_pub_message():
    enabled, text = _pinned_comment_cfg(
        _job(do_add_pub=True),
        {
            "short_pinned_comment_enabled": True,
            "short_pinned_comment_text": "COMMENT",
            "short_pub_message": PUB,
        },
    )

    assert enabled is True
    assert text == f"{PUB}\n\nCOMMENT"


def test_pinned_comment_override_text_keeps_the_pub_message_first():
    enabled, text = _pinned_comment_cfg(
        _job(do_add_pub=True, pinned_comment_text="OVERRIDE"),
        {"short_pinned_comment_enabled": True, "short_pinned_comment_text": "COMMENT", "short_pub_message": PUB},
    )

    assert enabled is True
    assert text == f"{PUB}\n\nOVERRIDE"


def test_pub_message_alone_is_posted_when_no_comment_text():
    enabled, text = _pinned_comment_cfg(
        _job(do_add_pub=True), {"short_pinned_comment_enabled": True, "short_pub_message": PUB}
    )

    assert enabled is True
    assert text == PUB


def test_pinned_comment_without_publicity_ignores_the_pub_message():
    enabled, text = _pinned_comment_cfg(
        _job(do_add_pub=False),
        {"short_pinned_comment_enabled": True, "short_pinned_comment_text": "COMMENT", "short_pub_message": PUB},
    )

    assert enabled is True
    assert text == "COMMENT"


def test_publicity_without_comment_text_does_not_enable_the_comment():
    enabled, text = _pinned_comment_cfg(
        _job(do_add_pub=True, do_pinned_comment=False),
        {"short_pinned_comment_enabled": False, "short_pub_message": PUB},
    )

    assert enabled is False


def test_disabled_pinned_comment_stays_disabled():
    enabled, text = _pinned_comment_cfg(
        _job(do_add_pub=True, do_pinned_comment=False),
        {"short_pinned_comment_enabled": True, "short_pinned_comment_text": "COMMENT", "short_pub_message": PUB},
    )

    assert enabled is False
    assert text == f"{PUB}\n\nCOMMENT"


def test_pinned_comment_without_pub_message_is_unchanged():
    enabled, text = _pinned_comment_cfg(
        _job(do_add_pub=True), {"short_pinned_comment_enabled": True, "short_pinned_comment_text": "COMMENT"}
    )

    assert enabled is True
    assert text == "COMMENT"


# ── Re-upload ─────────────────────────────────────────────────────────────────


def _reupload_cfg(monkeypatch):
    cfg = {
        "old": {"signature": "OLD SIG", "short_pub_message": "OLD PUB"},
        "new": {"signature": "NEW SIG", "short_pub_message": "NEW PUB"},
    }
    monkeypatch.setattr(
        short_reg, "_load_publish_cfg", lambda profile=None: cfg.get(profile or "", {})
    )


def _reupload_meta(tmp_path: Path, **extra) -> dict:
    final = tmp_path / "final.mp4"
    final.write_text("x")
    meta = {
        "completed_steps": [0, 1, 2, 3],
        "files": {"final_video": str(final)},
        "title": "T",
        "description_raw": "BODY",
        "profile": "old",
    }
    meta.update(extra)
    return meta


def test_reupload_prepends_the_target_pub_message(monkeypatch):
    _reupload_cfg(monkeypatch)
    meta = {
        "profile": "old",
        "description_raw": "BODY",
        "description_prefix": "Prefix",
        "source_urls": ["https://a.example"],
    }

    desc, raw = short_reg._rebuild_description(meta, "new", add_pub=True)

    assert desc == "NEW PUB\n\nPrefix\n\nSources:\n- https://a.example\n\nBODY\n\nNEW SIG"
    assert raw == "BODY"


def test_reupload_without_publicity_skips_the_pub_message(monkeypatch):
    _reupload_cfg(monkeypatch)
    meta = {"profile": "old", "description_raw": "BODY", "description_prefix": "Prefix"}

    desc, _ = short_reg._rebuild_description(meta, "new", add_pub=False)

    assert desc == "Prefix\n\nBODY\n\nNEW SIG"
    assert "PUB" not in desc


def test_reupload_legacy_meta_strips_the_old_pub_message(monkeypatch):
    _reupload_cfg(monkeypatch)
    meta = {"profile": "old", "description": "OLD PUB\n\nBODY\n\nOLD SIG"}

    desc, raw = short_reg._rebuild_description(meta, "new", add_pub=True)

    assert desc == "NEW PUB\n\nBODY\n\nNEW SIG"
    assert "OLD PUB" not in desc
    assert "OLD SIG" not in desc


def test_reupload_legacy_meta_never_carries_the_old_pub_message(monkeypatch):
    """Turning publicity off must still drop the previous channel's message."""
    _reupload_cfg(monkeypatch)
    meta = {"profile": "old", "description": "OLD PUB\n\nBODY\n\nOLD SIG"}

    desc, _ = short_reg._rebuild_description(meta, "new", add_pub=False)

    assert desc == "BODY\n\nNEW SIG"
    assert "OLD PUB" not in desc
    assert "NEW PUB" not in desc


def test_reupload_endpoint_forwards_the_checked_publicity(monkeypatch, tmp_path):
    _reupload_cfg(monkeypatch)
    (tmp_path / "new").mkdir()
    monkeypatch.setattr(short_reg, "get_profiles_config_base", lambda: tmp_path)
    monkeypatch.setattr(short_reg, "_load_meta", lambda s: _reupload_meta(tmp_path))
    monkeypatch.setattr(short_reg, "_is_busy", lambda: False)
    monkeypatch.setattr(short_reg, "_jobs", {})
    monkeypatch.setattr(short_reg, "_run_job_safely", _fake_run_job_safely)

    with _client() as client:
        r = client.post("/reupload", json={
            "source": __file__, "profile": "new", "do_add_pub": True,
        })

    assert r.status_code == 200, r.text
    job = short_reg._jobs[r.json()["job_id"]]
    assert job.do_add_pub is True
    assert job.description.startswith("NEW PUB")


def test_reupload_endpoint_follows_the_meta_when_unset(monkeypatch, tmp_path):
    _reupload_cfg(monkeypatch)
    (tmp_path / "new").mkdir()
    monkeypatch.setattr(short_reg, "get_profiles_config_base", lambda: tmp_path)
    monkeypatch.setattr(short_reg, "_load_meta", lambda s: _reupload_meta(tmp_path, do_add_pub=True))
    monkeypatch.setattr(short_reg, "_is_busy", lambda: False)
    monkeypatch.setattr(short_reg, "_jobs", {})
    monkeypatch.setattr(short_reg, "_run_job_safely", _fake_run_job_safely)

    with _client() as client:
        r = client.post("/reupload", json={"source": __file__, "profile": "new"})

    assert r.status_code == 200, r.text
    job = short_reg._jobs[r.json()["job_id"]]
    assert job.do_add_pub is True
    assert job.description.startswith("NEW PUB")


# ── Per-item choice: start, pool, meta ────────────────────────────────────────


async def _fake_run_job_safely(coro, job):
    """Never run the pipeline; just dispose of the coroutine it was given."""
    coro.close()


def test_start_endpoint_records_the_publicity_choice(monkeypatch, tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    monkeypatch.setattr(short_reg, "_load_publish_cfg", lambda profile=None: {})
    monkeypatch.setattr(short_reg, "_jobs", {})
    monkeypatch.setattr(short_reg, "_run_job_safely", _fake_run_job_safely)

    with _client() as client:
        r = client.post("/start", json={
            "source": str(video),
            "prompt_title": "t",
            "prompt_summary": "s",
            "do_add_pub": True,
        })

    assert r.status_code == 200, r.text
    assert short_reg._jobs[r.json()["job_id"]].do_add_pub is True


def test_start_endpoint_defaults_publicity_off(monkeypatch, tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    monkeypatch.setattr(short_reg, "_load_publish_cfg", lambda profile=None: {})
    monkeypatch.setattr(short_reg, "_jobs", {})
    monkeypatch.setattr(short_reg, "_run_job_safely", _fake_run_job_safely)

    with _client() as client:
        r = client.post("/start", json={
            "source": str(video), "prompt_title": "t", "prompt_summary": "s",
        })

    assert short_reg._jobs[r.json()["job_id"]].do_add_pub is False


def _isolate_pool(monkeypatch, pool_file: Path | None = None):
    monkeypatch.setattr(sp_pool, "_pool", [])
    monkeypatch.setattr(sp_pool, "_pool_auto_start", False)
    monkeypatch.setattr(sp_pool, "_save_pool_to_disk", lambda: None)
    monkeypatch.setattr(sp_pool, "start_pool", lambda: None)
    monkeypatch.setattr(sp_pool, "_get_video_duration_cli_sync", lambda p: 10.0)
    monkeypatch.setattr(sp_pool, "_load_meta", lambda s: {})
    if pool_file is not None:
        monkeypatch.setattr(sp_pool, "_pool_file", lambda: pool_file)


def test_add_to_pool_stores_the_publicity_choice(tmp_path, monkeypatch):
    _isolate_pool(monkeypatch)
    video = tmp_path / "clip.mp4"
    video.write_text("x")

    assert sp_pool.add_to_pool(str(video), do_add_pub=True)

    assert sp_pool._pool[0].do_add_pub is True


def test_pool_file_round_trip_keeps_the_publicity_choice(tmp_path, monkeypatch):
    pool_file = tmp_path / ".publish-pool.json"
    real_save = sp_pool._save_pool_to_disk
    _isolate_pool(monkeypatch, pool_file)
    monkeypatch.setattr(sp_pool, "_save_pool_to_disk", real_save)
    monkeypatch.setattr(sp_pool, "_pool", [
        sp_pool.PoolItem(source=str(tmp_path / "a.mp4"), do_add_pub=True),
    ])

    sp_pool._save_pool_to_disk()
    saved = json.loads(pool_file.read_text(encoding="utf-8"))["items"][0]
    assert saved["do_add_pub"] is True

    sp_pool._pool = []
    sp_pool._load_pool_from_disk()
    assert sp_pool._pool[0].do_add_pub is True


def test_pool_state_exposes_the_publicity_choice(tmp_path, monkeypatch):
    _isolate_pool(monkeypatch)
    sp_pool._pool.append(sp_pool.PoolItem(
        source=str(tmp_path / "a.mp4"), status="queued", do_add_pub=True,
    ))

    assert sp_pool.get_pool_state()["items"][0]["do_add_pub"] is True


def test_create_publish_job_forwards_the_publicity_choice(tmp_path, monkeypatch):
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    monkeypatch.setattr(short_reg, "_load_publish_cfg", lambda profile=None: {})
    monkeypatch.setattr(short_reg, "_load_meta", lambda s: {})

    assert short_reg._create_publish_job(str(video), do_add_pub=True).do_add_pub is True
    assert short_reg._create_publish_job(str(video)).do_add_pub is False


def test_meta_records_the_publicity_choice(tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    sp_utils._save_meta(_job(source=str(video), do_add_pub=True))

    meta = json.loads((tmp_path / "clip-meta.json").read_text(encoding="utf-8"))
    assert meta["do_add_pub"] is True


def test_resume_job_restores_the_publicity_choice(monkeypatch, tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_text("x")
    transcript = tmp_path / "clip_transcript.txt"
    transcript.write_text("hello")
    ass = tmp_path / "clip.ass"
    ass.write_text("[Events]")
    meta = {"do_add_pub": True, "files": {"transcript": str(ass), "transcript_txt": str(transcript)}}
    monkeypatch.setattr(short_reg, "_load_meta", lambda s: meta)
    monkeypatch.setattr(short_reg, "_load_publish_cfg", lambda profile=None: {})
    monkeypatch.setattr(short_reg, "_jobs", {})
    monkeypatch.setattr(short_reg, "_run_job_safely", _fake_run_job_safely)

    with _client() as client:
        r = client.post("/resume", json={
            "source": str(video), "prompt_title": "t", "prompt_summary": "s", "from_step": 3,
        })

    assert r.status_code == 200, r.text
    assert short_reg._jobs[r.json()["job_id"]].do_add_pub is True


# ── Config round-trip ─────────────────────────────────────────────────────────


def test_config_round_trips_the_pub_message(monkeypatch):
    stored = {"short_pub_message": "configured"}
    monkeypatch.setattr(short_reg, "_load_publish_cfg", lambda profile=None: dict(stored))
    monkeypatch.setattr(
        short_reg, "_save_publish_cfg", lambda pub, profile=None: stored.update(pub)
    )

    with _client() as client:
        assert client.get("/config", params={"profile": "p"}).json()["short_pub_message"] == "configured"
        r = client.post(
            "/config", params={"profile": "p"}, json={"short_pub_message": "  first line  "}
        )
        assert r.status_code == 200, r.text

    assert stored["short_pub_message"] == "first line"


# ── Run form / options ────────────────────────────────────────────────────────

SHORT_HTML = Path(__file__).parent.parent / "webux" / "short_publish" / "frontend.html"


def test_run_form_exposes_the_publicity_checkbox():
    html = SHORT_HTML.read_text(encoding="utf-8")

    assert 'id="addPub"' in html
    assert '<label for="addPub"' in html
    # Unchecked by default: the item decides, the config only holds the text.
    assert '<input type="checkbox" id="addPub">' in html
    # Every payload that starts or queues a run forwards it...
    assert html.count("do_add_pub: document.getElementById('addPub').checked") == 3
    # ...and a resume follows the item's recorded choice, not the form.
    assert "do_add_pub: null" in html
    # Profile-scoped: the checkbox is restored from the profile's config.
    assert "'addPub'" not in html.split("const UI_STATE_IDS = [")[1].split("];")[0]
