from __future__ import annotations

import pytest

from core.models import SearchResult

TITLE_HIT = SearchResult(
    source_plugin="youtube", source_id="v1", handle="yt-economie",
    title="Économie du don", excerpt="", score=1.0,
)
OTHER_HIT = SearchResult(
    source_plugin="youtube", source_id="v2", handle="yt-autre",
    title="Autre sujet", excerpt="economie mentioned here", score=1.0,
)
SAME_DOC_CHUNK_HIT = SearchResult(
    source_plugin="youtube", source_id="v1", handle="yt-economie",
    title="Économie du don", excerpt="another chunk", score=1.0,
)


class _FakeStore:
    def __init__(self):
        self.calls: list[str] = []
        self.pool_items: list[dict] = []

    def get_pool_items(self, source=None, status=None):
        self.calls.append("pool")
        items = self.pool_items
        if status is not None:
            items = [i for i in items if i["status"] == status]
        return items

    def title_search(self, query, limit, filters=None):
        self.calls.append("title")
        return [TITLE_HIT]

    def keyword_search(self, query, limit, filters=None):
        self.calls.append("keyword")
        return [OTHER_HIT, SAME_DOC_CHUNK_HIT]

    def semantic_search(self, vector, limit, filters=None):
        self.calls.append("semantic")
        return [OTHER_HIT, SAME_DOC_CHUNK_HIT]


class _FakeEmbedder:
    def __init__(self, *args, **kwargs):
        pass

    def embed_texts(self, texts):
        return [(texts[0], [1.0, 0.0])]


@pytest.fixture()
def client(monkeypatch):
    pytest.importorskip("httpx")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import core.embedder
    import webux.corpus_browser.register as mod

    store = _FakeStore()
    monkeypatch.setattr(
        mod,
        "_backend_factory",
        lambda profile=None: {
            "config": {}, "store": store, "engine": None,
            "plugins": {}, "profile": profile,
        },
    )
    monkeypatch.setattr(core.embedder, "Embedder", _FakeEmbedder)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/corpus_browser")
    return TestClient(app), store


def _handles(payload):
    return [r["handle"] for r in payload["results"]]


def test_scope_title_uses_title_search_only(client):
    http, store = client
    resp = http.get("/api/corpus_browser/search?q=economie&scope=title")
    assert resp.status_code == 200
    assert store.calls == ["title", "pool"]
    assert _handles(resp.json()) == ["yt-economie"]
    assert resp.json()["scope"] == "title"


def test_scope_transcript_never_searches_titles(client):
    http, store = client
    resp = http.get("/api/corpus_browser/search?q=economie&scope=transcript&mode=keyword")
    assert resp.status_code == 200
    assert store.calls == ["keyword"]
    assert _handles(resp.json()) == ["yt-autre", "yt-economie"]


def test_scope_all_puts_title_hits_first_and_dedupes(client):
    http, store = client
    resp = http.get("/api/corpus_browser/search?q=economie&mode=keyword")
    assert resp.status_code == 200
    assert store.calls == ["keyword", "title", "pool"]
    # The same document matched by title and by a chunk appears once, first.
    assert _handles(resp.json()) == ["yt-economie", "yt-autre"]
    assert resp.json()["scope"] == "all"


def test_scope_all_works_in_semantic_mode(client):
    http, store = client
    resp = http.get("/api/corpus_browser/search?q=economie&mode=semantic")
    assert resp.status_code == 200
    assert store.calls == ["semantic", "title", "pool"]
    assert _handles(resp.json()) == ["yt-economie", "yt-autre"]


def test_unknown_scope_is_rejected(client):
    http, _ = client
    resp = http.get("/api/corpus_browser/search?q=economie&scope=body")
    assert resp.status_code == 422


def test_empty_query_returns_nothing(client):
    http, store = client
    resp = http.get("/api/corpus_browser/search?q=%20&scope=all")
    assert resp.status_code == 200
    assert resp.json()["results"] == []
    assert store.calls == []


def test_state_synced_skips_pool_and_returns_docs_only(client):
    http, store = client
    resp = http.get("/api/corpus_browser/search?q=economie&state=synced")
    assert resp.status_code == 200
    # No pool lookup at all; only indexed documents are searched.
    assert "pool" not in store.calls
    assert _handles(resp.json()) == ["yt-economie", "yt-autre"]
    assert all(r["pool_status"] is None for r in resp.json()["results"])


def test_state_not_synced_returns_pool_only_matched_by_title(client):
    http, store = client
    store.pool_items = [
        {"source_plugin": "youtube", "source_id": "p1", "status": "pending",
         "metadata": {"title": "Économie du don (pool)"}},
        {"source_plugin": "youtube", "source_id": "p2", "status": "failed",
         "metadata": {"title": "Autre sujet"}},
    ]
    resp = http.get("/api/corpus_browser/search?q=economie&state=not-synced")
    assert resp.status_code == 200
    # Document search is skipped; only the not-synced queue is searched.
    assert "keyword" not in store.calls and "title" not in store.calls
    rows = resp.json()["results"]
    assert [r["handle"] for r in rows] == ["pool:youtube:p1"]
    assert rows[0]["pool_status"] == "pending"


def test_state_all_merges_docs_and_matching_pool(client):
    http, store = client
    store.pool_items = [
        {"source_plugin": "youtube", "source_id": "p1", "status": "pending",
         "metadata": {"title": "Économie du don (pool)"}},
    ]
    resp = http.get("/api/corpus_browser/search?q=economie&state=all")
    assert resp.status_code == 200
    handles = _handles(resp.json())
    # Document hits first, then the matching pool item.
    assert handles == ["yt-economie", "yt-autre", "pool:youtube:p1"]
