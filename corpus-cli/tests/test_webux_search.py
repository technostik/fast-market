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
    assert store.calls == ["title"]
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
    assert store.calls == ["keyword", "title"]
    # The same document matched by title and by a chunk appears once, first.
    assert _handles(resp.json()) == ["yt-economie", "yt-autre"]
    assert resp.json()["scope"] == "all"


def test_scope_all_works_in_semantic_mode(client):
    http, store = client
    resp = http.get("/api/corpus_browser/search?q=economie&mode=semantic")
    assert resp.status_code == 200
    assert store.calls == ["semantic", "title"]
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
