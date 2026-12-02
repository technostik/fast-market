"""`youtube delete` / `youtube video-info` — ownership safety and JSON output."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

import commands.delete.register as delete_mod
import commands.video_info.register as info_mod
from commands.delete.register import delete_cmd
from commands.video_info.register import video_info_cmd


class FakeClient:
    def __init__(self, statuses: dict[str, dict | None]):
        self.statuses = statuses
        self.deleted: list[str] = []

    def get_video_status(self, video_id: str):
        return self.statuses.get(video_id)

    def delete_video(self, video_id: str) -> None:
        self.deleted.append(video_id)


def _wire(monkeypatch, module, client, channel_id="MINE"):
    monkeypatch.setattr(module, "load_youtube_config", lambda: {"channel_id": channel_id})
    monkeypatch.setattr(module, "build_youtube_client", lambda config: client)


def test_delete_rejects_a_video_owned_by_another_channel(monkeypatch):
    client = FakeClient(
        {"v1": {"channel_id": "OTHER", "title": "Not mine", "privacy_status": "public"}}
    )
    _wire(monkeypatch, delete_mod, client)

    result = CliRunner().invoke(delete_cmd, ["v1", "-y", "-F", "json"])

    assert result.exit_code == 1
    assert client.deleted == []
    payload = json.loads(result.stdout)
    assert payload["deleted"] == []
    assert payload["skipped"][0]["reason"].startswith("owned by another channel")


def test_delete_refuses_a_missing_video(monkeypatch):
    client = FakeClient({})
    _wire(monkeypatch, delete_mod, client)

    result = CliRunner().invoke(delete_cmd, ["gone", "-y", "-F", "json"])

    assert result.exit_code == 1
    assert client.deleted == []
    assert json.loads(result.stdout)["skipped"][0]["reason"] == "video not found"


def test_delete_own_video(monkeypatch):
    client = FakeClient(
        {"v1": {"channel_id": "MINE", "title": "Mine", "privacy_status": "unlisted"}}
    )
    _wire(monkeypatch, delete_mod, client)

    result = CliRunner().invoke(delete_cmd, ["v1", "-y", "-F", "json"])

    assert result.exit_code == 0, result.output
    assert client.deleted == ["v1"]
    payload = json.loads(result.stdout)
    assert payload["deleted"] == [{"video_id": "v1", "title": "Mine"}]
    assert payload["failed"] == [] and payload["skipped"] == []


def test_delete_requires_confirmation_without_yes(monkeypatch):
    client = FakeClient({"v1": {"channel_id": "MINE", "title": "Mine"}})
    _wire(monkeypatch, delete_mod, client)

    result = CliRunner().invoke(delete_cmd, ["v1"], input="n\n")

    assert result.exit_code == 1
    assert client.deleted == []


def test_video_info_reports_found_and_missing(monkeypatch):
    client = FakeClient(
        {
            "v1": {
                "video_id": "v1",
                "channel_id": "MINE",
                "title": "Mine",
                "privacy_status": "unlisted",
                "upload_status": "processed",
            }
        }
    )
    _wire(monkeypatch, info_mod, client)

    result = CliRunner().invoke(video_info_cmd, ["v1", "gone", "-F", "json"])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert rows[0]["found"] is True
    assert rows[0]["channel_id"] == "MINE"
    assert rows[1] == {"video_id": "gone", "found": False}


def test_video_info_emits_structured_quota_error(monkeypatch):
    from common.youtube.client import QuotaExceededError

    class QuotaClient(FakeClient):
        def get_video_status(self, video_id):
            raise QuotaExceededError("quota gone")

    _wire(monkeypatch, info_mod, QuotaClient({}))

    result = CliRunner().invoke(video_info_cmd, ["v1", "-F", "json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error_type"] == "quota_exceeded"
    assert "quota gone" in payload["message"]
