"""Cross-profile YouTube actions in the Corpus Browser.

The orchestration is tested without HTTP or network: stores are in-memory and
every subprocess/yt-dlp boundary is monkeypatched. The contract that matters is
data safety — a copy is complete or rolled back, and the source is only deleted
after the destination has been verified.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.models import Chunk, Document
from storage.sqlalchemy_store import SQLAlchemyStore
from webux.corpus_browser import transfer


def _source_store() -> SQLAlchemyStore:
    store = SQLAlchemyStore(":memory:", profile="source")
    document = Document(
        source_plugin="youtube",
        source_id="v1",
        title="Original title",
        raw_text="transcript body",
        handle="yt-original-v1",
        profile="source",
        url="https://www.youtube.com/watch?v=v1",
        duration_seconds=120,
        privacy_status="public",
        metadata={
            "id": "v1",
            "url": "https://www.youtube.com/watch?v=v1",
            "description": "the description",
            "tags": ["alpha", "beta"],
            "channel_id": "SRCCHAN",
            "channel_title": "Source channel",
            "channel_handle": "@source",
            "published_at": "2024-01-01T00:00:00Z",
        },
    )
    store.upsert_document(document, "hash-v1")
    store.replace_chunks(
        "youtube",
        "v1",
        [
            Chunk(
                source_plugin="youtube",
                source_id="v1",
                chunk_index=0,
                content="transcript body",
                content_hash="chunk-hash",
                embedding=[0.25, 0.75],
            )
        ],
    )
    store.upsert_pool_item(
        "youtube", "v1", "synced", metadata=document.metadata, synced_at="2024-01-01"
    )
    return store


def _dest_store() -> SQLAlchemyStore:
    return SQLAlchemyStore(":memory:", profile="dest")


def _item(store: SQLAlchemyStore) -> dict:
    return transfer.resolve_selection(store, ["yt-original-v1"])[0]


def test_get_chunks_roundtrip():
    store = _source_store()
    chunks = store.get_chunks("youtube", "v1")
    assert len(chunks) == 1
    assert chunks[0].embedding == [0.25, 0.75]
    assert chunks[0].content_hash == "chunk-hash"


def test_copy_corpus_entry_reproduces_document_and_chunks():
    source, dest = _source_store(), _dest_store()
    handle = transfer.copy_corpus_entry(
        source,
        dest,
        _item(source),
        new_video_id="new1",
        new_url="https://www.youtube.com/watch?v=new1",
        privacy="unlisted",
        source_profile="source",
        dest_profile="dest",
        dest_channel={"channel_id": "DESTCHAN", "channel_title": "Dest channel"},
    )

    copied = dest.get_document("youtube", "new1")
    assert copied is not None
    assert copied["profile"] == "dest"
    assert copied["handle"] == handle
    assert copied["raw_text"] == "transcript body"
    assert copied["privacy_status"] == "unlisted"
    assert copied["duration_seconds"] == 120
    assert copied["metadata"]["id"] == "new1"
    assert copied["metadata"]["channel_id"] == "DESTCHAN"
    assert "channel_handle" not in copied["metadata"]
    assert copied["metadata"]["transferred_from"]["video_id"] == "v1"
    assert copied["metadata"]["transferred_from"]["profile"] == "source"

    chunks = dest.get_chunks("youtube", "new1")
    assert len(chunks) == 1
    assert chunks[0].embedding == [0.25, 0.75]

    pool = dest.get_pool_items("youtube", status=None)
    assert [(row["source_id"], row["status"]) for row in pool] == [("new1", "synced")]


def test_remove_items_deletes_document_and_chunks_only():
    store = _source_store()
    other = Document(
        source_plugin="youtube",
        source_id="keep",
        title="Keep",
        raw_text="keep",
        handle="yt-keep",
    )
    store.upsert_document(other, "hash-keep")

    result = transfer.remove_items(
        store,
        transfer.resolve_selection(store, ["yt-original-v1"]),
        source_profile="source",
        delete_youtube=False,
    )

    assert result["done"] == 1 and result["failed"] == 0
    assert store.get_document("youtube", "v1") is None
    assert store.get_chunks("youtube", "v1") == []
    assert store.get_document("youtube", "keep") is not None


def test_remove_items_deletes_pool_row():
    store = SQLAlchemyStore(":memory:", profile="source")
    store.upsert_pool_item("youtube", "p1", "pending", metadata={"title": "Pool video"})
    items = transfer.resolve_selection(store, ["pool:youtube:p1"])
    assert items[0]["kind"] == "pool"

    result = transfer.remove_items(
        store, items, source_profile="source", delete_youtube=False
    )
    assert result["done"] == 1
    assert store.get_pool_items("youtube", status=None) == []


def test_remove_items_can_delete_from_youtube(monkeypatch):
    store = _source_store()
    calls = []
    monkeypatch.setattr(
        transfer,
        "delete_videos",
        lambda profile, ids: calls.append((profile, list(ids))) or {"deleted": []},
    )

    result = transfer.remove_items(
        store,
        transfer.resolve_selection(store, ["yt-original-v1"]),
        source_profile="source",
        delete_youtube=True,
    )

    assert result["done"] == 1
    assert calls == [("source", ["v1"])]
    assert store.get_document("youtube", "v1") is None


def test_remove_items_keeps_document_when_youtube_delete_fails(monkeypatch):
    store = _source_store()

    def _boom(profile, ids):
        raise transfer.TransferError("not the owner")

    monkeypatch.setattr(transfer, "delete_videos", _boom)
    result = transfer.remove_items(
        store,
        transfer.resolve_selection(store, ["yt-original-v1"]),
        source_profile="source",
        delete_youtube=True,
    )

    assert result["failed"] == 1
    assert "not the owner" in result["items"][0]["error"]
    assert store.get_document("youtube", "v1") is not None


def _stub_media(monkeypatch, tmp_path):
    video = tmp_path / "v1.mp4"
    video.write_bytes(b"fake mp4")
    monkeypatch.setattr(
        transfer,
        "download_video",
        lambda url, video_id, **kwargs: video,
    )
    monkeypatch.setattr(transfer, "download_thumbnail", lambda vid, workdir: None)


def _stub_upload(monkeypatch, calls):
    def _upload(profile, path, **kwargs):
        calls.append((profile, path, kwargs))
        return {
            "ok": True,
            "video_id": "new1",
            "url": "https://www.youtube.com/watch?v=new1",
        }

    monkeypatch.setattr(transfer, "upload_video", _upload)


def _stub_verify(monkeypatch, calls):
    def _verify(profile, video_id, **kwargs):
        calls.append((profile, video_id, kwargs))
        return {
            "found": True,
            "channel_id": kwargs["channel_id"],
            "channel_title": "Dest channel",
            "upload_status": "succeeded",
            "privacy_status": kwargs["privacy"],
        }

    monkeypatch.setattr(transfer, "verify_upload", _verify)


def test_transfer_video_only_does_not_touch_corpora(monkeypatch, tmp_path):
    source, dest = _source_store(), _dest_store()
    _stub_media(monkeypatch, tmp_path)
    uploads, verifies = [], []
    _stub_upload(monkeypatch, uploads)
    _stub_verify(monkeypatch, verifies)

    result = transfer.transfer_items(
        [_item(source)],
        source_profile="source",
        source_config={},
        source_store=source,
        dest_profile="dest",
        dest_store=dest,
        dest_channel_id="DESTCHAN",
        mode="video",
        privacy="unlisted",
    )

    assert result["done"] == 1, result
    assert uploads[0][0] == "dest"
    assert uploads[0][2]["title"] == "Original title"
    assert uploads[0][2]["tags"] == ["alpha", "beta"]
    assert uploads[0][2]["privacy"] == "unlisted"
    assert verifies[0][2]["channel_id"] == "DESTCHAN"
    assert dest.get_document("youtube", "new1") is None
    assert source.get_document("youtube", "v1") is not None


def test_transfer_with_corpus_copies_entry(monkeypatch, tmp_path):
    source, dest = _source_store(), _dest_store()
    _stub_media(monkeypatch, tmp_path)
    _stub_upload(monkeypatch, [])
    _stub_verify(monkeypatch, [])

    result = transfer.transfer_items(
        [_item(source)],
        source_profile="source",
        source_config={},
        source_store=source,
        dest_profile="dest",
        dest_store=dest,
        dest_channel_id="DESTCHAN",
        mode="video+corpus",
        privacy="unlisted",
    )

    assert result["done"] == 1, result
    assert result["items"][0]["new_handle"]
    assert dest.get_document("youtube", "new1")["metadata"]["id"] == "new1"
    assert source.get_document("youtube", "v1") is not None


def test_full_transfer_deletes_source_after_verification(monkeypatch, tmp_path):
    source, dest = _source_store(), _dest_store()
    _stub_media(monkeypatch, tmp_path)
    _stub_upload(monkeypatch, [])
    _stub_verify(monkeypatch, [])
    deletes = []
    monkeypatch.setattr(
        transfer,
        "delete_videos",
        lambda profile, ids: deletes.append((profile, list(ids))) or {"deleted": []},
    )

    result = transfer.transfer_items(
        [_item(source)],
        source_profile="source",
        source_config={},
        source_store=source,
        dest_profile="dest",
        dest_store=dest,
        dest_channel_id="DESTCHAN",
        mode="full",
        privacy="unlisted",
    )

    assert result["done"] == 1, result
    assert deletes == [("source", ["v1"])]
    assert source.get_document("youtube", "v1") is None
    assert dest.get_document("youtube", "new1") is not None


def test_failed_corpus_copy_rolls_back_the_destination_video(monkeypatch, tmp_path):
    source, dest = _source_store(), _dest_store()
    _stub_media(monkeypatch, tmp_path)
    _stub_upload(monkeypatch, [])
    _stub_verify(monkeypatch, [])
    deletes = []
    monkeypatch.setattr(
        transfer,
        "delete_videos",
        lambda profile, ids: deletes.append((profile, list(ids))) or {"deleted": []},
    )

    def _boom(*args, **kwargs):
        raise transfer.TransferError("corpus copy failed")

    monkeypatch.setattr(transfer, "copy_corpus_entry", _boom)

    result = transfer.transfer_items(
        [_item(source)],
        source_profile="source",
        source_config={},
        source_store=source,
        dest_profile="dest",
        dest_store=dest,
        dest_channel_id="DESTCHAN",
        mode="video+corpus",
        privacy="unlisted",
    )

    assert result["failed"] == 1
    assert "corpus copy failed" in result["items"][0]["error"]
    assert deletes == [("dest", ["new1"])]
    assert source.get_document("youtube", "v1") is not None


def test_full_transfer_does_not_roll_back_once_source_is_deleted(monkeypatch, tmp_path):
    source, dest = _source_store(), _dest_store()
    _stub_media(monkeypatch, tmp_path)
    _stub_upload(monkeypatch, [])
    _stub_verify(monkeypatch, [])
    deletes = []
    monkeypatch.setattr(
        transfer,
        "delete_videos",
        lambda profile, ids: deletes.append((profile, list(ids))) or {"deleted": []},
    )

    # Source video deletion succeeds, source corpus deletion then fails.
    monkeypatch.setattr(source, "delete_document", lambda *a, **k: False)

    result = transfer.transfer_items(
        [_item(source)],
        source_profile="source",
        source_config={},
        source_store=source,
        dest_profile="dest",
        dest_store=dest,
        dest_channel_id="DESTCHAN",
        mode="full",
        privacy="unlisted",
    )

    assert result["failed"] == 0
    assert result["items"][0]["warning"] == "source corpus document was already gone"
    # Only the source YouTube deletion happened; the destination copy is kept.
    assert deletes == [("source", ["v1"])]
    assert dest.get_document("youtube", "new1") is not None


def test_full_transfer_keeps_source_when_destination_still_processing(monkeypatch, tmp_path):
    """Landed-but-slow must not delete the source nor roll back the upload."""
    source, dest = _source_store(), _dest_store()
    _stub_media(monkeypatch, tmp_path)
    _stub_upload(monkeypatch, [])
    deletes = []
    monkeypatch.setattr(
        transfer,
        "delete_videos",
        lambda profile, ids: deletes.append((profile, list(ids))) or {"deleted": []},
    )

    # verify_upload returns the private marker: on-channel, still transcoding.
    monkeypatch.setattr(
        transfer,
        "verify_upload",
        lambda profile, video_id, **kwargs: {
            "found": True,
            "channel_id": kwargs["channel_id"],
            "upload_status": "uploaded",
            "privacy_status": kwargs["privacy"],
            "_processing": True,
        },
    )

    result = transfer.transfer_items(
        [_item(source)],
        source_profile="source",
        source_config={},
        source_store=source,
        dest_profile="dest",
        dest_store=dest,
        dest_channel_id="DESTCHAN",
        mode="full",
        privacy="unlisted",
    )

    assert result["failed"] == 0
    assert "still processing" in result["items"][0]["warning"]
    # Source is kept (no delete call at all) and the upload is not rolled back.
    assert deletes == []
    assert source.get_document("youtube", "v1") is not None
    assert dest.get_document("youtube", "new1") is not None


def test_quota_error_aborts_the_batch(monkeypatch, tmp_path):
    source, dest = _source_store(), _dest_store()
    _stub_media(monkeypatch, tmp_path)
    monkeypatch.setattr(
        transfer,
        "upload_video",
        lambda *a, **k: (_ for _ in ()).throw(transfer.QuotaExceeded("daily limit")),
    )

    with pytest.raises(transfer.QuotaExceeded, match="step 'upload'"):
        transfer.transfer_items(
            [_item(source)],
            source_profile="source",
            source_config={},
            source_store=source,
            dest_profile="dest",
            dest_store=dest,
            dest_channel_id="DESTCHAN",
            mode="video",
            privacy="unlisted",
        )


def test_cli_tail_extracts_message_from_multiline_json():
    """A multi-line Google error body must yield its message, not a bare '}'."""
    import subprocess

    body = (
        '{\n  "error": {\n    "code": 403,\n'
        '    "message": "The request cannot be completed because you have '
        'exceeded your quota.",\n    "status": "RESOURCE_EXHAUSTED"\n  }\n}'
    )
    proc = subprocess.CompletedProcess(args=["youtube"], returncode=1, stdout=body)
    tail = transfer._cli_tail(proc)
    assert "exceeded your quota" in tail
    assert tail.strip() != "}"


def test_cli_tail_skips_bare_brace_when_no_json():
    """Plain multi-line text ending in '}' returns the last real line."""
    import subprocess

    proc = subprocess.CompletedProcess(
        args=["youtube"], returncode=1, stdout="line one\nsecond line\n}"
    )
    assert transfer._cli_tail(proc) == "second line"


def test_preflight_rejects_same_profile_and_unknown_mode(monkeypatch):
    monkeypatch.setattr(transfer, "destination_channel", lambda profile: "DESTCHAN")
    monkeypatch.setattr(transfer, "check_destination_auth", lambda profile: None)
    items = [_item(_source_store())]

    with pytest.raises(transfer.TransferError, match="must differ"):
        transfer.preflight(items, source_profile="same", dest_profile="same", mode="video")
    with pytest.raises(transfer.TransferError, match="Unknown transfer mode"):
        transfer.preflight(
            items, source_profile="source", dest_profile="dest", mode="nope"
        )


def _stub_video_info(monkeypatch, statuses):
    """Feed verify_upload a scripted sequence of video_info dicts."""
    seq = list(statuses)

    def _info(profile, video_id):
        return seq.pop(0) if seq else seq_last[0]

    seq_last = [statuses[-1]]
    monkeypatch.setattr(transfer, "video_info", _info)


def test_verify_upload_accepts_succeeded(monkeypatch):
    _stub_video_info(
        monkeypatch,
        [
            {
                "found": True,
                "channel_id": "DESTCHAN",
                "upload_status": "succeeded",
                "privacy_status": "unlisted",
            }
        ],
    )
    result = transfer.verify_upload(
        "dest", "new1", channel_id="DESTCHAN", privacy="unlisted", sleep=lambda _: None
    )
    assert result["upload_status"] == "succeeded"


def test_verify_upload_accepts_processed(monkeypatch):
    """YouTube's real terminal state is 'processed' (after ~30-60s)."""
    _stub_video_info(
        monkeypatch,
        [
            {
                "found": True,
                "channel_id": "DESTCHAN",
                "upload_status": "processed",
                "privacy_status": "unlisted",
            }
        ],
    )
    result = transfer.verify_upload(
        "dest", "new1", channel_id="DESTCHAN", privacy="unlisted", sleep=lambda _: None
    )
    assert result["upload_status"] == "processed"


def test_verify_upload_landed_but_slow_returns_processing_marker(monkeypatch):
    """Landed on-channel but still 'uploaded' at budget end → success + marker.

    This is the case that used to delete a good upload: the video is on the
    right channel, just transcoding slowly. It must NOT raise.
    """
    _stub_video_info(
        monkeypatch,
        [
            {
                "found": True,
                "channel_id": "DESTCHAN",
                "upload_status": "uploaded",
                "privacy_status": "unlisted",
            }
        ],
    )
    result = transfer.verify_upload(
        "dest",
        "new1",
        channel_id="DESTCHAN",
        privacy="unlisted",
        attempts=2,
        sleep=lambda _: None,
    )
    assert result["_processing"] is True
    assert result["channel_id"] == "DESTCHAN"


def test_verify_upload_never_landed_raises(monkeypatch):
    """Never on the expected channel → failure (rollback is appropriate)."""
    _stub_video_info(
        monkeypatch,
        [
            {
                "found": False,
                "channel_id": "",
                "upload_status": "",
                "privacy_status": "",
            }
        ],
    )
    with pytest.raises(transfer.TransferError, match="never appeared"):
        transfer.verify_upload(
            "dest",
            "new1",
            channel_id="DESTCHAN",
            privacy="unlisted",
            attempts=2,
            sleep=lambda _: None,
        )


def test_verify_upload_reports_progress(monkeypatch):
    """on_progress fires each poll with status and elapsed seconds."""
    _stub_video_info(
        monkeypatch,
        [
            {
                "found": True,
                "channel_id": "DESTCHAN",
                "upload_status": "uploaded",
                "privacy_status": "unlisted",
            },
            {
                "found": True,
                "channel_id": "DESTCHAN",
                "upload_status": "processed",
                "privacy_status": "unlisted",
            },
        ],
    )
    seen: list[tuple[int, str | None, float]] = []
    transfer.verify_upload(
        "dest",
        "new1",
        channel_id="DESTCHAN",
        privacy="unlisted",
        delay=5.0,
        sleep=lambda _: None,
        on_progress=lambda a, s, e: seen.append((a, s, e)),
    )
    assert seen  # at least one progress callback fired
    assert seen[0][1] == "uploaded"


def test_verify_upload_raises_on_failed(monkeypatch):
    _stub_video_info(
        monkeypatch,
        [
            {
                "found": True,
                "channel_id": "DESTCHAN",
                "upload_status": "failed",
                "failure_reason": "codec not allowed",
                "privacy_status": "unlisted",
            }
        ],
    )
    with pytest.raises(transfer.TransferError, match="failed processing"):
        transfer.verify_upload(
            "dest", "new1", channel_id="DESTCHAN", privacy="unlisted", sleep=lambda _: None
        )


def test_require_youtube_rejects_foreign_sources_and_pool_transfers():
    with pytest.raises(transfer.TransferError, match="Only YouTube"):
        transfer.require_youtube([{"source_plugin": "obsidian", "kind": "doc"}])

    with pytest.raises(transfer.TransferError, match="Sync the selected pool"):
        transfer.require_youtube(
            [{"source_plugin": "youtube", "kind": "pool", "handle": "pool:youtube:p1"}],
            docs_only=True,
        )


@pytest.fixture()
def api(monkeypatch):
    """HTTP wiring with an in-memory store and a fake destination channel."""
    pytest.importorskip("httpx")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import webux.corpus_browser.register as mod

    store = SQLAlchemyStore(":memory:", profile="source")
    note = Document(
        source_plugin="obsidian",
        source_id="n1",
        title="A note",
        raw_text="note body",
        handle="ob-a-note",
        url="obsidian://note",
        metadata={},
    )
    store.upsert_document(note, "hash-n1")
    store.upsert_pool_item(
        "youtube", "poolvid", "pending", metadata={"title": "Pooled"}, profile="source"
    )
    monkeypatch.setattr(
        mod,
        "_backend_factory",
        lambda profile=None: {
            "config": {},
            "store": store,
            "engine": None,
            "plugins": {},
            "profile": profile or "source",
        },
    )
    monkeypatch.setattr(transfer, "destination_channel", lambda profile: "DESTCHAN")
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/corpus_browser")
    return TestClient(app), store


def test_remove_without_youtube_delete_accepts_any_source(api):
    http, store = api

    resp = http.post(
        "/api/corpus_browser/remove",
        json={"handles": ["ob-a-note"], "delete_youtube": False},
    )

    assert resp.status_code == 200, resp.text
    assert store.get_document("obsidian", "n1") is None


def test_delete_from_youtube_rejects_non_youtube_rows(api):
    http, store = api

    resp = http.post(
        "/api/corpus_browser/remove",
        json={"handles": ["ob-a-note"], "delete_youtube": True},
    )

    assert resp.status_code == 400
    assert "Only YouTube" in resp.json()["detail"]
    assert store.get_document("obsidian", "n1") is not None


def test_transfer_rejects_same_profile(api):
    http, _ = api

    resp = http.post(
        "/api/corpus_browser/transfer",
        json={"handles": ["yt-original-v1"], "to_profile": "source", "mode": "video"},
    )

    assert resp.status_code == 400
    assert "must differ" in resp.json()["detail"]


def test_transfer_rejects_pool_rows(api):
    http, _ = api

    resp = http.post(
        "/api/corpus_browser/transfer",
        json={
            "handles": ["pool:youtube:poolvid"],
            "to_profile": "dest",
            "mode": "video",
        },
    )

    assert resp.status_code == 400
    assert "Sync the selected pool" in resp.json()["detail"]


def test_transfer_rejects_unknown_mode(api):
    http, _ = api

    resp = http.post(
        "/api/corpus_browser/transfer",
        json={"handles": ["yt-original-v1"], "to_profile": "dest", "mode": "nope"},
    )

    assert resp.status_code == 400
    assert "Unknown mode" in resp.json()["detail"]


def test_resolve_downloaded_prefers_mp4_and_ignores_partials(tmp_path):
    target = tmp_path / "v1.mp4"
    (tmp_path / "v1.webm.part").write_bytes(b"partial")

    assert transfer._resolve_downloaded(target, "v1") is None

    other = tmp_path / "v1.mkv"
    other.write_bytes(b"video")
    assert transfer._resolve_downloaded(target, "v1") == other

    target.write_bytes(b"video")
    assert transfer._resolve_downloaded(target, "v1") == target
