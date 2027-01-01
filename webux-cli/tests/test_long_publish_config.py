from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import webux.long_publish.register as reg
import webux.long_publish.utils as pub_utils
from common.core.config import ConfigError
from webux.long_publish.models import DEFAULT_VIDEO_EXTENSIONS


@pytest.fixture
def store(monkeypatch):
    data = {}
    monkeypatch.setattr(reg, "_load_publish_cfg", lambda: dict(data))
    monkeypatch.setattr(reg, "_save_publish_cfg", lambda pub: data.update(pub))
    # GET /config migrates the real youtube config. Keep this fixture off disk.
    monkeypatch.setattr(reg, "_migrate_publish_cfg_if_needed", lambda: False)
    return data


def _cfg_payload(**over):
    base = dict(
        video_source_path="/x", video_extensions="mp4", signature="",
        signature_video_path="", default_title_prompt="", default_description_prompt="",
        default_thumbnail_prompt="", default_thumbnail_overlay_prompt="",
        thumbnail_engine="", thumbnail_overlay_fg="", thumbnail_overlay_bg="",
        thumbnail_overlay_size_pct=0, thumbnail_overlay_offset=0,
        modal_usage_url="", transcript_mode="normal",
        transcript_model="medium", transcript_language="fr",
    )
    base.update(over)
    return base


def test_config_roundtrip_overlay_defaults(store):
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(reg.router)
    from fastapi import FastAPI
    app = FastAPI(); app.include_router(reg.router)
    with TestClient(app) as client:
        r = client.post("/config", json=_cfg_payload(
            thumbnail_overlay_size_pct=120, thumbnail_overlay_offset=10))
        assert r.status_code == 200
        assert store["thumbnail_overlay_size_pct"] == 120
        assert store["thumbnail_overlay_offset"] == 10
        cfg = client.get("/config").json()
    assert cfg["thumbnail_overlay_size_pct"] == 120
    assert cfg["thumbnail_overlay_offset"] == 10


def test_config_roundtrip_dual_offsets(store):
    from fastapi import FastAPI
    app = FastAPI(); app.include_router(reg.router)
    with TestClient(app) as client:
        r = client.post("/config", json=_cfg_payload(
            thumbnail_overlay_offset_text=-15, thumbnail_overlay_offset_band=20))
        assert r.status_code == 200
        assert store["thumbnail_overlay_offset_text"] == -15
        assert store["thumbnail_overlay_offset_band"] == 20
        cfg = client.get("/config").json()
    assert cfg["thumbnail_overlay_offset_text"] == -15
    assert cfg["thumbnail_overlay_offset_band"] == 20


def test_publish_overlay_legacy_single_offset_splits():
    pub = {"thumbnail_overlay_offset": 6}
    fg, bg, effect, size_pct, offset_text, offset_band, band_size = pub_utils.publish_overlay(pub)
    assert offset_text == 6 and offset_band == 6


def test_publish_overlay_dedicated_zero_beats_legacy():
    pub = {
        "thumbnail_overlay_offset": 6,
        "thumbnail_overlay_offset_text": -9,
        "thumbnail_overlay_offset_band": 0,
    }
    *_, offset_text, offset_band, band_size = pub_utils.publish_overlay(pub)
    assert offset_text == -9 and offset_band == 0


def test_append_overlay_flags_dual_offsets():
    cmd = pub_utils.append_overlay_flags(
        ["image"], effect="band", offset_text=-4, offset_band=7, band_size=33
    )
    assert cmd == [
        "image", "--overlay-effect", "band",
        "--overlay-offset-text", "-4", "--overlay-offset-band", "7",
        "--overlay-band-size", "33",
    ]


def test_config_roundtrip_default_category(store):
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(reg.router)
    with TestClient(app) as client:
        r = client.post("/config", json=_cfg_payload(default_category="28"))
        assert r.status_code == 200
        assert store["default_category"] == "28"
        cfg = client.get("/config").json()
    assert cfg["default_category"] == "28"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("mp4,mkv", True),
        ("mkv, mp4", True),
        ("MP4,MKV", True),
        ("mp4,mkv,webm", False),
        ("mp4", False),
        ("mp4,mkv,mov", False),
        ("", False),
    ],
)
def test_needs_webm_migration(raw, expected):
    assert pub_utils._needs_webm_migration(raw) is expected


def test_append_subtitle_flag():
    assert pub_utils.append_subtitle_flag(["image", "overlay"], "  ") == ["image", "overlay"]
    assert pub_utils.append_subtitle_flag(["image"], " line ") == ["image", "--subtitle", "line"]


def test_needs_webm_migration_rejects_non_string():
    with pytest.raises(ConfigError):
        pub_utils._needs_webm_migration(["mp4", "mkv"])


def _patch_publish_cfg(monkeypatch, publish: dict) -> dict:
    state = {"youtube": {"publish": dict(publish)}}

    def load(_name):
        return {"youtube": {"publish": dict(state["youtube"]["publish"])}}

    def save(pub):
        state["youtube"]["publish"] = dict(pub)

    monkeypatch.setattr(pub_utils, "load_tool_config", load)
    monkeypatch.setattr(pub_utils, "_save_publish_cfg", save)
    return state


def test_migrate_legacy_extensions_persists_webm(monkeypatch):
    state = _patch_publish_cfg(monkeypatch, {"video_extensions": "mp4,mkv", "signature": "keep"})
    assert pub_utils._migrate_publish_cfg_if_needed() is True
    assert state["youtube"]["publish"]["video_extensions"] == DEFAULT_VIDEO_EXTENSIONS
    assert state["youtube"]["publish"]["signature"] == "keep"
    assert pub_utils._migrate_publish_cfg_if_needed() is False


def test_migrate_leaves_custom_extension_list(monkeypatch):
    state = _patch_publish_cfg(monkeypatch, {"video_extensions": "mp4"})
    assert pub_utils._migrate_publish_cfg_if_needed() is False
    assert state["youtube"]["publish"]["video_extensions"] == "mp4"


def test_migrate_raises_when_publish_is_not_a_mapping(monkeypatch):
    monkeypatch.setattr(
        pub_utils, "load_tool_config", lambda _name: {"youtube": {"publish": "mp4,mkv"}}
    )
    with pytest.raises(ConfigError):
        pub_utils._migrate_publish_cfg_if_needed()


def test_get_config_returns_migrated_extensions(monkeypatch):
    state = _patch_publish_cfg(monkeypatch, {"video_extensions": "mkv,mp4", "signature": "s"})
    monkeypatch.setattr(reg, "_migrate_publish_cfg_if_needed", pub_utils._migrate_publish_cfg_if_needed)
    monkeypatch.setattr(reg, "_load_publish_cfg", pub_utils._load_publish_cfg)
    monkeypatch.setattr(reg, "_save_publish_cfg", pub_utils._save_publish_cfg)

    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(reg.router)
    with TestClient(app) as client:
        cfg = client.get("/config").json()
    assert cfg["video_extensions"] == DEFAULT_VIDEO_EXTENSIONS
    assert state["youtube"]["publish"]["video_extensions"] == DEFAULT_VIDEO_EXTENSIONS
    assert cfg["signature"] == "s"


def test_list_videos_includes_webm_by_default(tmp_path):
    (tmp_path / "clip.webm").write_bytes(b"x")
    (tmp_path / "clip.mp4").write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("no")
    (tmp_path / "clip_nosilence.webm").write_bytes(b"x")

    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(reg.router)
    with TestClient(app) as client:
        listed = client.get("/list-videos", params={"path": str(tmp_path)})
        omitted = client.get(
            "/list-videos",
            params={"path": str(tmp_path), "extensions": "mp4,mkv"},
        )
    assert listed.status_code == 200
    assert {v["name"] for v in listed.json()["videos"]} == {"clip.webm", "clip.mp4"}
    assert {v["name"] for v in omitted.json()["videos"]} == {"clip.mp4"}


def _write_meta(tmp_path: Path, stem: str, completed: list[int], skipped: list[int]):
    src = tmp_path / f"{stem}.webm"
    src.write_bytes(b"x")
    meta = {
        "source": str(src),
        "completed_steps": completed,
        "skipped_steps": skipped,
        "files": {},
    }
    (tmp_path / f"{stem}-long-meta.json").write_text(json.dumps(meta))
    return src


def test_list_videos_keeps_source_when_upload_was_skipped(tmp_path):
    """A run that finished processing but skipped the tail steps (no upload)
    must stay selectable — it was never published."""
    _write_meta(tmp_path, "clip", [0, 1, 2], [3, 4, 5])

    from fastapi import FastAPI
    app = FastAPI(); app.include_router(reg.router)
    with TestClient(app) as client:
        listed = client.get("/list-videos", params={"path": str(tmp_path)})
    assert listed.status_code == 200
    videos = {v["name"]: v for v in listed.json()["videos"]}
    assert "clip.webm" in videos
    assert videos["clip.webm"]["resumable"] is True


def test_list_videos_hides_fully_uploaded_source(tmp_path):
    """A run with every step completed (upload done) stays hidden."""
    _write_meta(tmp_path, "clip", [0, 1, 2, 3, 4, 5], [])

    from fastapi import FastAPI
    app = FastAPI(); app.include_router(reg.router)
    with TestClient(app) as client:
        listed = client.get("/list-videos", params={"path": str(tmp_path)})
    assert listed.status_code == 200
    assert {v["name"] for v in listed.json()["videos"]} == set()
