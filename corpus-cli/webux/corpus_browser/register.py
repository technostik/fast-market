from __future__ import annotations

import contextlib
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel

from common import structlog

from core.pool_enrich import EnrichResult

router = APIRouter()

_TOOL_ROOT = Path(__file__).resolve().parents[2]

logger = structlog.get_logger(__name__)


# ─── In-memory background job registry ────────────────────────────────────────
#
# Jobs (scan / field sync) can run for minutes, far beyond a synchronous HTTP
# request timeout. State is kept in a process-local dict: it is transient
# process state, not durable business data — no SQL table. Known limitation:
# job state does not survive a server restart (acceptable for this use case).
_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fold(text: str) -> str:
    """Lowercase and strip accents so "economie" matches "Économie"."""
    import unicodedata

    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def _new_job(kind: str, payload: dict[str, Any]) -> str:
    job_id = str(uuid.uuid4())
    with _JOBS_LOCK:
        _JOBS[job_id] = {
            "kind": kind,
            "status": "running",
            "created_at": _now_iso(),
            "finished_at": None,
            "payload": payload,
            "result": None,
            "error": None,
        }
    return job_id


def _get_job(job_id: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job else None


def _update_job(job_id: str, **fields: Any) -> None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            job.update(fields)


def _job_response(job_id: str) -> dict[str, Any]:
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Unknown job id")
    return {
        "job_id": job_id,
        "kind": job.get("kind"),
        "status": job.get("status"),
        "result": job.get("result"),
        "error": job.get("error"),
    }


# ─── error mapping: structured, never inferred from error strings ────────────


def _map_error(exc: Exception) -> dict[str, Any]:
    from core.sync_errors import APIRateLimitError

    if isinstance(exc, APIRateLimitError):
        return {
            "type": "quota_exceeded",
            "message": str(exc),
            "quota_reset_at": exc.quota_reset_at,
        }
    return {"type": "unknown", "message": str(exc)}


# ─── backend seam ─────────────────────────────────────────────────────────────

_BACKEND_CACHE: dict[str, dict[str, Any]] = {}


def _validated_profile(profile: str | None) -> str | None:
    """Return the profile name, or 400 for a malformed one (never a bad path)."""
    if not profile:
        return None
    from common.core.profile import ProfileError, validate_profile_name

    try:
        return validate_profile_name(profile)
    except ProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@contextlib.contextmanager
def _profile_context(profile: str | None):
    """Temporarily pin ``FASTMARKET_PROFILE`` so config/paths resolve per profile.

    The webux toolbar keeps the selected profile client-side (localStorage); the
    server process has its own active profile. Every profile-scoped request must
    re-pin the environment while it loads config and opens a corpus DB. Same
    pattern as the publish plugins' ``_profile_context``.
    """
    profile = _validated_profile(profile)
    old = os.environ.get("FASTMARKET_PROFILE")
    try:
        if profile:
            os.environ["FASTMARKET_PROFILE"] = profile
        else:
            os.environ.pop("FASTMARKET_PROFILE", None)
        yield
    finally:
        if old is None:
            os.environ.pop("FASTMARKET_PROFILE", None)
        else:
            os.environ["FASTMARKET_PROFILE"] = old


def _backend_factory(profile: str | None = None) -> dict[str, Any]:
    """Build (and cache per profile) the corpus backend for one process.

    ``profile`` is the persona selected in the webux toolbar (the "local"
    profile), not necessarily the server process's active profile. It selects
    both the corpus DB to read/write and the plugin config (e.g. YouTube
    credentials), so switching profile in the UI actually switches the corpus.

    Heavy imports live here so handlers stay lazy. Tests replace this
    function wholesale with fakes.
    """
    from common.core.profile import resolve_profile

    resolved = _validated_profile(profile) or resolve_profile()
    cache_key = f"profile:{resolved}"
    cached = _BACKEND_CACHE.get(cache_key)
    if cached is not None:
        return cached

    from common.core.config import load_config
    from core.embedder import Embedder
    from core.sync_engine import SyncEngine
    from storage.sqlalchemy_store import SQLAlchemyStore

    with _profile_context(resolved):
        config = load_config()
        store = SQLAlchemyStore(config.get("db_path"), profile=resolved)
        plugins = _build_plugins_lenient(config, resolved)
        engine = SyncEngine(
            store, Embedder(batch_size=int(config.get("embed_batch_size", 32)))
        )
    backend = {
        "config": config,
        "store": store,
        "engine": engine,
        "plugins": plugins,
        "profile": resolved,
    }
    _BACKEND_CACHE[cache_key] = backend
    return backend


def _build_plugins_lenient(
    config: dict, profile: str | None = None
) -> dict[str, Any]:
    """Build source plugins for one profile, skipping the ones misconfigured there.

    A profile may legitimately lack a plugin's config (e.g. technostik has no
    Obsidian vault). Browsing that profile's corpus must still work, so a failed
    plugin is logged and skipped instead of failing the whole page.
    """
    from common.core.registry import discover_plugins

    try:
        manifests = discover_plugins(config, tool_root=_TOOL_ROOT)
    except Exception:
        logger.warning(
            "corpus_browser_plugin_discovery_failed", profile=profile, exc_info=True
        )
        return {}
    built: dict[str, Any] = {}
    for name, manifest in manifests.items():
        plugin_cls = (
            getattr(manifest, "source_plugin_class", None)
            or getattr(manifest, "provider_class", None)
            or getattr(manifest, "engine_class", None)
        )
        if plugin_cls is None:
            continue
        try:
            built[name] = plugin_cls(config)
        except Exception as exc:
            logger.warning(
                "corpus_browser_plugin_build_failed",
                profile=profile,
                plugin=name,
                error=str(exc),
            )
    return built


def _discover_operations(profile: str | None = None) -> dict[str, Any]:
    from common.core.registry import discover_operations

    return discover_operations(
        _backend_factory(profile)["config"], tool_root=_TOOL_ROOT
    )


def _operation_list(profile: str | None = None) -> list[dict[str, Any]]:
    ops = _discover_operations(profile)
    return [
        {"name": m.name, "field": m.field, "applies_to": m.applies_to}
        for m in sorted(ops.values(), key=lambda m: m.name)
        if m.field
    ]


def _scan_source_worker(store: Any, plugin, debug: bool = False):
    """Thin wrapper over core.scan — tests fake quota mid-walk through this."""
    from core.scan import scan_source

    return scan_source(plugin, store, debug=debug)


def _enrich_worker(store: Any, source: str, **kwargs):
    """Thin wrapper over core.pool_enrich — tests replace this wholesale."""
    from core.pool_enrich import enrich_pool_items

    return enrich_pool_items(store, source, **kwargs)


def _enrich_docs_worker(store: Any, source: str, **kwargs):
    """Thin wrapper over core.pool_enrich.enrich_documents — tests replace this."""
    from core.pool_enrich import enrich_documents

    return enrich_documents(store, source, **kwargs)


# ─── API: fields, operations, sources ─────────────────────────────────────────


@router.get("/fields")
def fields(
    source: Optional[str] = Query(None, description="Filter fields by source plugin"),
    profile: Optional[str] = Query(None, description="Profile/persona to read"),
):
    """Field definitions applicable to a source (or the common ones for "all")."""
    all_fields = _backend_factory(profile)["store"].list_field_definitions()
    if source:
        applicable = [f for f in all_fields if f.get("applies_to") in ("all", source)]
    else:
        applicable = [f for f in all_fields if f.get("applies_to") == "all"]
    return {"source": source, "fields": applicable}


@router.get("/operations")
def operations(
    profile: Optional[str] = Query(None, description="Profile/persona to read"),
):
    """Registered field-producing operations for bulk actions (derived fields)."""
    return {"operations": _operation_list(profile)}


@router.get("/sources")
def get_sources(
    profile: Optional[str] = Query(None, description="Profile/persona to read"),
):
    backend = _backend_factory(profile)
    known = set(backend["store"].list_sources())
    try:
        known |= set(backend["plugins"].keys())
    except Exception:
        # Plugin misconfiguration must not break the read-only sources listing.
        logger.warning("plugin_discovery_failed_for_sources", exc_info=True)
    return {"sources": sorted(known)}


@router.get("/profiles")
def profiles(
    profile: Optional[str] = Query(None, description="Profile/persona in use"),
):
    """Profiles that can receive a YouTube transfer, with their channel id.

    The toolbar keeps the current profile client-side; a transfer needs to know
    which other profiles have a YouTube channel configured. Only config is read
    here — no network call, so the modal opens instantly. Authentication is
    checked once when the job starts.
    """
    from common.core.config import load_youtube_config
    from common.core.paths import get_profiles_config_base
    from common.core.profile import resolve_profile

    current = _validated_profile(profile) or resolve_profile()
    base = get_profiles_config_base()
    names = (
        sorted(
            path.name
            for path in base.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )
        if base.exists()
        else []
    )
    rows = []
    for name in names:
        if name == "_shared":
            continue
        channel_id = ""
        error = None
        try:
            with _profile_context(name):
                channel_id = str(load_youtube_config().get("channel_id") or "")
        except Exception as exc:  # malformed profile config must not break the list
            error = str(exc)
        rows.append(
            {
                "name": name,
                "channel_id": channel_id,
                "youtube_ready": bool(channel_id) and error is None,
                "current": name == current,
                "error": error,
            }
        )
    return {
        "profiles": rows,
        "current": current,
        "current_channel_id": next(
            (row["channel_id"] for row in rows if row["current"]), ""
        ),
    }


# ─── browse / search / document / stats ───────────────────────────────────────

# Pool rows (scanned but not yet indexed) reuse the doc row shape; the row
# conversion, filtering and sorting live in core.pool_rows, shared with the CLI.
from core.pool_rows import select_pool_rows

# Metadata keys already surfaced as first-class columns — never repeated as
# extra per-source columns.
_CORE_META_COLUMNS = {
    "id", "title", "url", "duration_seconds", "published_at", "updated_at",
}


def _source_extra_meta_keys(store: Any, source: str) -> set[str]:
    """Metadata keys present on docs/pool items of one source (column candidates)."""
    keys: set[str] = set()
    try:
        docs = store.list_documents_extended(
            source=source, order_by="date", limit=120
        )
        for doc in docs:
            keys |= set(doc.get("metadata", {}).keys())
    except Exception as exc:  # malformed metadata must not break the column list
        logger.warning("extra_meta_keys_scan_failed", error=str(exc))
    try:
        for item in store.get_pool_items(source, status=None):
            keys |= set((item.get("metadata") or {}).keys())
    except Exception as exc:
        logger.warning("extra_meta_keys_pool_failed", error=str(exc))
    return keys - _CORE_META_COLUMNS


@router.get("/columns")
def columns(
    source: Optional[str] = Query(None, description="Columns for one source, or common ones"),
    profile: Optional[str] = Query(None, description="Profile/persona to read"),
):
    """Extra table columns.

    Without a source: only common declared fields (applies_to=all).
    With a source: all declared fields applicable to that source plus every
    metadata key this source's plugin stores (documents + scanned pool).
    """
    all_fields = _backend_factory(profile)["store"].list_field_definitions()
    if source:
        applicable = [f for f in all_fields if f.get("applies_to") in ("all", source)]
        declared = [{"name": f["name"], "kind": "field"} for f in applicable]
        meta_keys = sorted(_source_extra_meta_keys(_backend_factory(profile)["store"], source))
        return {
            "source": source,
            "columns": [{"name": k, "kind": "meta"} for k in meta_keys] + declared,
        }
    common = [f for f in all_fields if f.get("applies_to") == "all"]
    return {"source": None, "columns": [{"name": f["name"], "kind": "field"} for f in common]}


# ─── column visibility prefs, persisted in the corpus tool config ─────────────
#
# The browser stores which fixed columns / dynamic fields are hidden in the
# tool config (browser_columns key) so the selection survives sessions and is
# shared across devices/terminals, not locked to one browser's localStorage.

_COLUMN_PREFS_KEY = "browser_columns"


def _column_prefs_path(profile: str | None = None) -> Path:
    from common.core.config import get_tool_config_path

    return get_tool_config_path("corpus", _validated_profile(profile))


def _read_raw_tool_config(profile: str | None = None) -> dict[str, Any]:
    import yaml

    path = _column_prefs_path(profile)
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        logger.warning("corpus_browser_tool_config_unreadable", error=str(exc))
        return {}
    return data if isinstance(data, dict) else {}


def _read_column_prefs(profile: str | None = None) -> dict[str, list[str]]:
    prefs = _read_raw_tool_config(profile).get(_COLUMN_PREFS_KEY) or {}
    if not isinstance(prefs, dict):
        prefs = {}
    return {
        "fixedOff": [str(k) for k in prefs.get("fixedOff", []) if isinstance(k, str)],
        "fieldsOff": [str(k) for k in prefs.get("fieldsOff", []) if isinstance(k, str)],
    }


def _write_column_prefs(
    fixed_off: list[str], fields_off: list[str], profile: str | None = None
) -> None:
    from common.core.yaml_utils import dump_yaml

    data = _read_raw_tool_config(profile)
    data[_COLUMN_PREFS_KEY] = {"fixedOff": list(fixed_off), "fieldsOff": list(fields_off)}
    _column_prefs_path(profile).write_text(
        dump_yaml(data, sort_keys=False), encoding="utf-8"
    )


class _ColumnPrefsBody(BaseModel):
    fixedOff: list[str] = []
    fieldsOff: list[str] = []


@router.get("/columns/prefs")
def get_column_prefs(
    profile: Optional[str] = Query(None, description="Profile/persona"),
) -> dict[str, list[str]]:
    """Hidden columns, persisted in the profile's corpus tool config."""
    return _read_column_prefs(profile)


@router.post("/columns/prefs")
def save_column_prefs(
    body: _ColumnPrefsBody,
    profile: Optional[str] = Query(None, description="Profile/persona"),
) -> dict[str, bool]:
    """Persist hidden columns in the profile's corpus tool config."""
    _write_column_prefs(body.fixedOff, body.fieldsOff, profile)
    return {"ok": True}


def _count_shorts_hidden(
    store: Any,
    source: str | None,
    state: str | None,
    video_type: str | None,
    profile: str | None = None,
) -> int:
    """Count pool candidates the short/long filter hides (known durations only)."""
    from core.pool_rows import select_pool_rows
    from storage.sqlalchemy_store import SearchFilters, YOUTUBE_SHORT_MAX_SECONDS

    if video_type not in ("short", "long") or state == "synced":
        return 0
    no_short_filter = SearchFilters(source=source, video_type=None, profile=profile)
    rows = select_pool_rows(store, source, state or "all", no_short_filter)
    if video_type == "long":
        return sum(1 for r in rows if (r["duration_seconds"] or 0) <= YOUTUBE_SHORT_MAX_SECONDS)
    return sum(1 for r in rows if (r["duration_seconds"] or 0) > YOUTUBE_SHORT_MAX_SECONDS)


@router.get("/browse")
def browse(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    source: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    min_duration: Optional[int] = Query(None, ge=0),
    max_duration: Optional[int] = Query(None, ge=0),
    video_type: Optional[str] = Query(None, pattern="^(short|long)$"),
    profile: Optional[str] = Query(None, description="Profile/persona to read"),
    order_by: str = Query("date"),
    order_desc: bool = Query(True),
    missing_field: Optional[str] = Query(None),
    state: Optional[str] = Query(
        None,
        pattern="^(all|synced|not-synced|pending|failed|excluded)$",
        description="Which pool state to show: all (default), synced (indexed "
        "docs only), not-synced (pending/failed/excluded), or one state.",
    ),
):
    from core.pool_rows import row_sort_key
    from storage.sqlalchemy_store import SearchFilters

    if order_by.startswith("field:"):
        field_name = order_by.split(":", 1)[1]
        if not re.fullmatch(r"[a-z][a-z0-9_]*", field_name):
            raise HTTPException(
                status_code=400, detail=f"Invalid field name in order_by: {field_name}"
            )

    backend = _backend_factory(profile)
    store = backend["store"]
    filters = SearchFilters(
        source=source,
        since=since,
        until=until,
        min_duration=min_duration,
        max_duration=max_duration,
        video_type=video_type,
        missing_field=missing_field,
        profile=profile,
    )
    try:
        # Docs are only merged in for the "all"/"synced" views. The pending /
        # failed / excluded / not-synced states show the sync queue only, so
        # they stay consistent with `corpus list --state ...`.
        docs = []
        if state in (None, "all", "synced"):
            docs = store.list_documents_extended(
                source=source,
                filters=filters,
                order_by=order_by,
                reverse=not order_desc,
                limit=200000,
            )
        # "View all" (no state / state=all) shows indexed documents AND every
        # not-synced pool item in one merged table.
        pool_rows = select_pool_rows(store, source, state or "all", filters)
        # How many pool candidates the short/long filter hid (explains an empty
        # queue: "everything pending is a Short").
        shorts_hidden = _count_shorts_hidden(store, source, state, video_type, profile)
        total = len(docs) + len(pool_rows)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rows = docs + pool_rows
    rows.sort(key=lambda r: row_sort_key(r, order_by), reverse=order_desc)
    return {"items": rows[offset: offset + limit], "total": total, "shorts_hidden": shorts_hidden}


@router.get("/search")
def search(
    q: str = Query(""),
    mode: str = Query("keyword", pattern="^(keyword|semantic)$"),
    scope: str = Query(
        "all",
        pattern="^(all|title|transcript)$",
        description="Where to look: titles, transcripts, or both (default).",
    ),
    limit: int = Query(500, ge=1, le=500),
    source: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    min_duration: Optional[int] = Query(None, ge=0),
    max_duration: Optional[int] = Query(None, ge=0),
    video_type: Optional[str] = Query(None, pattern="^(short|long)$"),
    profile: Optional[str] = Query(None, description="Profile/persona to read"),
    state: Optional[str] = Query(
        None,
        pattern="^(all|synced|not-synced|pending|failed|excluded)$",
        description="Which pool state to search: all (default, indexed docs + "
        "not-synced pool), synced (indexed docs only), not-synced / pending / "
        "failed / excluded (the not-yet-indexed queue only). Pool items have no "
        "indexed transcript, so they match the query by title only.",
    ),
):
    from core.embedder import Embedder
    from core.pool_rows import select_pool_rows
    from storage.sqlalchemy_store import SearchFilters, search_documents

    store = _backend_factory(profile)["store"]
    filters = SearchFilters(
        source=source,
        since=since,
        until=until,
        min_duration=min_duration,
        max_duration=max_duration,
        video_type=video_type,
        profile=profile,
    )

    if not q.strip():
        return {"query": q, "mode": mode, "scope": scope, "results": []}

    # Title matching is lexical (titles are not embedded and not in the chunk
    # FTS index), so "title" scope ignores the mode.
    embedder = Embedder() if mode == "semantic" and scope != "title" else None

    # Indexed documents only for the "all"/"synced"/None views; the not-synced
    # states show the scan queue only, consistent with /browse and `corpus list`.
    results = []
    if state in (None, "all", "synced"):
        results = search_documents(
            store, embedder, q, mode, scope, limit, filters
        )

    # Pool (scanned, not-indexed) items match by title only — they have no
    # indexed transcript. "all" merges them after the document hits. Matching
    # is accent-insensitive so "economie" finds "Économie" (French titles).
    if state not in ("synced",) and scope in ("all", "title"):
        needle = _fold(q.strip())
        pool_hits = [
            row for row in select_pool_rows(store, source, state or "all", filters)
            if needle in _fold(row.get("title") or "")
        ]
    else:
        pool_hits = []

    return {
        "query": q,
        "mode": mode,
        "scope": scope,
        "results": [
            {
                "handle": r.handle,
                "source_plugin": r.source_plugin,
                "source_id": r.source_id,
                "title": r.title,
                "excerpt": r.excerpt,
                "score": r.score,
                "profile": r.profile,
                "duration": r.duration_seconds,
                "pool_status": None,
            }
            for r in results
        ] + [
            {
                "handle": row["handle"],
                "source_plugin": row["source_plugin"],
                "source_id": row.get("source_id"),
                "title": row.get("title"),
                "excerpt": "",
                "score": 0,
                "profile": row.get("profile"),
                "duration": row.get("duration_seconds"),
                "pool_status": row.get("pool_status"),
            }
            for row in pool_hits
        ],
    }


@router.get("/document/{handle}")
def show_document(
    handle: str,
    profile: Optional[str] = Query(None, description="Profile/persona to read"),
):
    store = _backend_factory(profile)["store"]
    doc = store.get_document_by_handle(handle)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return doc


@router.get("/stats")
def stats(
    profile: Optional[str] = Query(None, description="Profile/persona to read"),
):
    return {"stats": _backend_factory(profile)["store"].status()}


# ─── POST /scan + GET /scan/status ────────────────────────────────────────────


class _ScanRequest(BaseModel):
    source: str = "all"
    profile: Optional[str] = None


@router.post("/scan")
def start_scan(
    req: _ScanRequest,
    background_tasks: BackgroundTasks,
    profile: Optional[str] = Query(None, description="Profile/persona to act on"),
):
    resolved = profile or req.profile
    plugins = _backend_factory(resolved)["plugins"]
    if req.source != "all" and req.source not in plugins:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown source plugin: {req.source}. Available: {sorted(plugins)}",
        )
    job_id = _new_job("scan", {"source": req.source, "profile": resolved})
    background_tasks.add_task(_run_scan_job, job_id)
    return {"job_id": job_id, "status": "running", "source": req.source}


@router.get("/scan/status/{job_id}")
def scan_status(job_id: str):
    """running|done|error.

    error.type == "quota_exceeded" carries quota_reset_at; every other failure
    is error.type == "unknown" with the raw message. Partial results are kept
    in `result` so interrupted runs report their processed count.
    """
    return _job_response(job_id)


def _run_scan_job(job_id: str) -> None:
    payload = _get_job(job_id).get("payload", {})
    source_req = payload.get("source", "all")
    profile = payload.get("profile")
    result: dict[str, Any] = {
        "source": source_req,
        "per_source": [],
        "processed": 0,
        "added": 0,
        "refreshed": 0,
        "requeued": 0,
    }
    try:
        with _profile_context(profile):
            backend = _backend_factory(profile)
            plugins = backend["plugins"]
            sources = sorted(plugins) if source_req == "all" else [source_req]
            for name in sources:
                summary = _scan_source_worker(backend["store"], plugins[name])
                data = summary.to_dict()
                result["per_source"].append(data)
                result["processed"] += int(data.get("processed", 0))
                result["added"] += int(data.get("added", 0))
                result["refreshed"] += int(data.get("refreshed", 0))
                result["requeued"] += int(data.get("requeued", 0))
                # Partial progress is persisted so a later failure keeps the counts.
                _update_job(job_id, result=result)
        _update_job(job_id, status="done", result=result, finished_at=_now_iso())
    except Exception as exc:
        logger.exception("corpus_browser_scan_job_failed", job_id=job_id, source=source_req)
        _update_job(job_id, status="error", error=_map_error(exc), result=result)


# ─── POST /enrich + GET /enrich/status (yt-dlp pool metadata enrichment) ─────


class _EnrichRequest(BaseModel):
    source: Optional[str] = None
    handles: Optional[list[str]] = None
    limit: Optional[int] = None
    concurrency: int = 4
    profile: Optional[str] = None


@router.post("/enrich")
def start_enrich(
    req: _EnrichRequest,
    background_tasks: BackgroundTasks,
    profile: Optional[str] = Query(None, description="Profile/persona to act on"),
):
    """Bulk-fill metadata (duration, views, tags, ...) via yt-dlp — no YouTube
    API quota involved. Mirrors `corpus enrich`.

    Without ``handles`` it targets every non-synced pool item of the source.
    With ``handles`` it enriches the selected items regardless of sync state:
    ``pool:<source>:<id>`` handles address pool (not-synced) items, any other
    handle (a document handle) addresses an already-indexed document."""
    resolved = profile or req.profile
    backend = _backend_factory(resolved)
    plugins = backend["plugins"]
    source = req.source
    if source is None:
        # Mirror `corpus enrich`: default to the YouTube plugin when present,
        # else the first plugin (enrichment is yt-dlp/YouTube specific).
        source = "youtube" if "youtube" in plugins else next(iter(plugins), None)
    if source and source not in plugins:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown source plugin: {source}. "
                   f"Available: {sorted(plugins)}",
        )
    payload = {
        "source": source,
        "handles": req.handles,
        "limit": req.limit,
        "concurrency": req.concurrency or 4,
        "profile": resolved,
    }
    job_id = _new_job("enrich", payload)
    background_tasks.add_task(_run_enrich_job, job_id)
    return {"job_id": job_id, "status": "running", "source": source}


@router.get("/enrich/status/{job_id}")
def enrich_status(job_id: str):
    return _job_response(job_id)


def _partition_enrich_handles(store: Any, source: str, handles: list[str]) -> tuple[list[str], list[str]]:
    """Split enrich handles into pool source_ids and document source_ids.

    ``pool:<source>:<id>`` handles map to pool (not-synced) items; any other
    handle is looked up as an indexed document of the requested source.
    """
    pool_ids: list[str] = []
    doc_ids: list[str] = []
    for h in handles:
        if h.startswith(f"pool:{source}:") and len(h.split(":", 2)) == 3:
            pool_ids.append(h.split(":", 2)[2])
        else:
            doc = store.get_document_by_handle(h)
            if doc and doc.get("source_plugin") == source:
                doc_ids.append(doc["source_id"])
    return pool_ids, doc_ids


def _merge_enrich_results(source: str, *results: EnrichResult) -> EnrichResult:
    merged = EnrichResult(source=source)
    for res in results:
        merged.processed += res.processed
        merged.enriched += res.enriched
        merged.skipped += res.skipped
        merged.failed += res.failed
        merged.failures += res.failures
        if res.aborted:
            merged.aborted = True
            merged.abort_reason = merged.abort_reason or res.abort_reason
    return merged


def _run_enrich_job(job_id: str) -> None:
    payload = _get_job(job_id).get("payload", {})
    profile = payload.get("profile")
    result: dict[str, Any] | None = None
    try:
        backend = _backend_factory(profile)
        store = backend["store"]
        source = payload.get("source")
        if not source:
            raise HTTPException(
                status_code=400,
                detail="No source plugin available to enrich.",
            )
        concurrency = int(payload.get("concurrency") or 4)
        handles = payload.get("handles")
        with _profile_context(profile):
            if handles:
                pool_ids, doc_ids = _partition_enrich_handles(store, source, handles)
                if not pool_ids and not doc_ids:
                    raise HTTPException(
                        status_code=400,
                        detail="No pool or synced handles matched the requested source.",
                    )
                pool_result = _enrich_worker(store, source, source_ids=pool_ids, concurrency=concurrency)
                doc_result = _enrich_docs_worker(store, source, source_ids=doc_ids, concurrency=concurrency)
            else:
                # Bulk "Enrich all": non-synced pool items only (unchanged behaviour).
                pool_result = _enrich_worker(
                    store, source, source_ids=None, limit=payload.get("limit"),
                    concurrency=concurrency,
                )
                doc_result = EnrichResult(source=source)
        summary = _merge_enrich_results(source, pool_result, doc_result)
        result = summary.to_dict()
        _update_job(job_id, status="done", result=result, finished_at=_now_iso())
    except Exception as exc:
        logger.exception("corpus_browser_enrich_job_failed", job_id=job_id, source=payload.get("source"))
        _update_job(job_id, status="error", error=_map_error(exc), result=result)


# ─── POST /sync-pool + GET /sync-pool/status (index selected pool items) ──────


class _SyncPoolRequest(BaseModel):
    source: str
    handles: list[str]
    profile: Optional[str] = None


@router.post("/sync-pool")
def start_sync_pool(
    req: _SyncPoolRequest,
    background_tasks: BackgroundTasks,
    profile: Optional[str] = Query(None, description="Profile/persona to act on"),
):
    """Fetch and index the given not-synced pool items into the corpus.
    ``handles`` are pool handles (pool:<source>:<id>). Syncing a pool item is
    an operation like any other: select videos in the browser, then Sync."""
    resolved = profile or req.profile
    backend = _backend_factory(resolved)
    if req.source not in backend["plugins"]:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown source plugin: {req.source}. "
                   f"Available: {sorted(backend['plugins'])}",
        )
    if not req.handles:
        raise HTTPException(status_code=400, detail="No pool handles provided.")
    payload = {"source": req.source, "handles": req.handles, "profile": resolved}
    job_id = _new_job("sync-pool", payload)
    background_tasks.add_task(_run_sync_pool_job, job_id)
    return {"job_id": job_id, "status": "running", "source": req.source}


@router.get("/sync-pool/status/{job_id}")
def sync_pool_status(job_id: str):
    return _job_response(job_id)


def _sync_pool_worker(store: Any, engine: Any, plugin, pool_items, vault_path=None):
    """Thin wrapper over SyncEngine.sync_pool_items — tests replace this."""
    return engine.sync_pool_items(plugin, pool_items, vault_path=vault_path)


def _run_sync_pool_job(job_id: str) -> None:
    payload = _get_job(job_id).get("payload", {})
    profile = payload.get("profile")
    result: dict[str, Any] | None = None
    try:
        backend = _backend_factory(profile)
        store = backend["store"]
        source = payload["source"]
        wanted = set(payload.get("handles") or [])
        pool_items = [
            i for i in store.get_pool_items(source, status=None)
            if f"pool:{source}:{i['source_id']}" in wanted
        ]
        if not pool_items:
            raise HTTPException(
                status_code=400,
                detail="None of the given handles matched pool items.",
            )
        with _profile_context(profile):
            sync_result = _sync_pool_worker(
                backend["store"],
                backend["engine"],
                backend["plugins"][source],
                pool_items,
                vault_path=None,
            )
        result = {
            "source": sync_result.source,
            "processed": sync_result.processed,
            "indexed": sync_result.indexed,
            "skipped": sync_result.skipped,
            "failures": [
                {"source_id": f.source_id, "error": f.error}
                for f in sync_result.failures
            ],
            "warning": sync_result.warning,
        }
        _update_job(job_id, status="done", result=result, finished_at=_now_iso())
    except Exception as exc:
        logger.exception(
            "corpus_browser_sync_pool_job_failed",
            job_id=job_id,
            source=payload.get("source"),
        )
        _update_job(job_id, status="error", error=_map_error(exc), result=result)


# ─── POST /resync + GET /resync/status (re-fetch transcripts of synced docs) ──


class _ResyncRequest(BaseModel):
    source: str
    handles: list[str]
    profile: Optional[str] = None


@router.post("/resync")
def start_resync(
    req: _ResyncRequest,
    background_tasks: BackgroundTasks,
    profile: Optional[str] = Query(None, description="Profile/persona to act on"),
):
    """Re-fetch the content (transcript) of already-indexed documents.

    ``handles`` are document handles (not pool handles). Documents whose content
    changed are re-chunked and re-embedded; unchanged ones are skipped. Stored
    metadata is preserved."""
    resolved = profile or req.profile
    backend = _backend_factory(resolved)
    if req.source not in backend["plugins"]:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown source plugin: {req.source}. "
                   f"Available: {sorted(backend['plugins'])}",
        )
    if not req.handles:
        raise HTTPException(status_code=400, detail="No document handles provided.")
    job_id = _new_job(
        "resync",
        {"source": req.source, "handles": req.handles, "profile": resolved},
    )
    background_tasks.add_task(_run_resync_job, job_id)
    return {"job_id": job_id, "status": "running", "source": req.source}


@router.get("/resync/status/{job_id}")
def resync_status(job_id: str):
    return _job_response(job_id)


def _run_resync_job(job_id: str) -> None:
    payload = _get_job(job_id).get("payload", {})
    profile = payload.get("profile")
    result: dict[str, Any] | None = None
    try:
        backend = _backend_factory(profile)
        source = payload["source"]
        with _profile_context(profile):
            sync_result = backend["engine"].sync_documents(
                backend["plugins"][source], payload.get("handles") or []
            )
        result = {
            "source": sync_result.source,
            "processed": sync_result.processed,
            "indexed": sync_result.indexed,
            "skipped": sync_result.skipped,
            "failures": [
                {"source_id": f.source_id, "error": f.error}
                for f in sync_result.failures
            ],
            "warning": sync_result.warning,
        }
        _update_job(job_id, status="done", result=result, finished_at=_now_iso())
    except Exception as exc:
        logger.exception(
            "corpus_browser_resync_job_failed",
            job_id=job_id,
            source=payload.get("source"),
        )
        _update_job(job_id, status="error", error=_map_error(exc), result=result)


# ─── POST /sync + GET /sync/status (reuses SyncEngine.sync_field) ─────────────


class _SyncRequest(BaseModel):
    field: str
    source: Optional[str] = None
    handles: Optional[list[str]] = None
    limit: Optional[int] = None
    since: Optional[str] = None
    until: Optional[str] = None
    min_duration: Optional[int] = None
    max_duration: Optional[int] = None
    profile: Optional[str] = None


@router.post("/sync")
def start_sync(
    req: _SyncRequest,
    background_tasks: BackgroundTasks,
    profile: Optional[str] = Query(None, description="Profile/persona to act on"),
):
    resolved = profile or req.profile
    backend = _backend_factory(resolved)
    store = backend["store"]
    if not store.get_field_definition(req.field):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Field '{req.field}' is not declared. Declare it with "
                "`corpus field create` first."
            ),
        )
    if not any(op["field"] == req.field for op in _operation_list(resolved)):
        raise HTTPException(
            status_code=400,
            detail=f"No registered operation produces field '{req.field}'.",
        )
    if req.source and req.source != "all":
        if req.source not in backend["plugins"]:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown source plugin: {req.source}. "
                       f"Available: {sorted(backend['plugins'])}",
            )

    payload = {
        "field": req.field,
        "source": req.source,
        "handles": req.handles,
        "limit": req.limit,
        "since": req.since,
        "until": req.until,
        "min_duration": req.min_duration,
        "max_duration": req.max_duration,
        "profile": resolved,
    }
    job_id = _new_job("sync", payload)
    background_tasks.add_task(_run_sync_job, job_id)
    return {"job_id": job_id, "status": "running", "field": req.field}


@router.get("/sync/status/{job_id}")
def sync_status(job_id: str):
    return _job_response(job_id)


def _run_sync_job(job_id: str) -> None:
    from storage.sqlalchemy_store import SearchFilters

    payload = _get_job(job_id).get("payload", {})
    profile = payload.get("profile")
    result: dict[str, Any] | None = None
    try:
        backend = _backend_factory(profile)
        manifest = next(
            (m for m in _discover_operations(profile).values()
             if m.field == payload.get("field")),
            None,
        )
        if manifest is None:
            raise HTTPException(
                status_code=400,
                detail=f"No registered operation produces field '{payload['field']}'.",
            )
        operation = manifest.operation_class(backend["config"])
        filters = SearchFilters(
            since=payload.get("since"),
            until=payload.get("until"),
            min_duration=payload.get("min_duration"),
            max_duration=payload.get("max_duration"),
            profile=profile,
        )
        source = None if payload.get("source") in (None, "all") else payload["source"]
        with _profile_context(profile):
            sync_result = backend["engine"].sync_field(
                payload["field"],
                operation,
                source=source,
                limit=payload.get("limit") or 1000,
                handles=payload.get("handles"),
                filters=filters,
            )
        result = {
            "field": payload["field"],
            "source": source,
            "processed": sync_result.processed,
            "indexed": sync_result.indexed,
            "skipped": sync_result.skipped,
            "failures": [
                {"source_id": f.source_id, "error": f.error}
                for f in sync_result.failures
            ],
            "warning": sync_result.warning,
        }
        _update_job(job_id, status="done", result=result, finished_at=_now_iso())
    except Exception as exc:
        logger.exception(
            "corpus_browser_sync_job_failed",
            job_id=job_id,
            field=payload.get("field"),
        )
        _update_job(job_id, status="error", error=_map_error(exc), result=result)


# ─── POST /remove + POST /transfer (cross-profile YouTube actions) ───────────


class _RemoveRequest(BaseModel):
    handles: list[str]
    delete_youtube: bool = False
    profile: Optional[str] = None


class _TransferRequest(BaseModel):
    handles: list[str]
    to_profile: str
    mode: str = "video+corpus"
    privacy: str = "unlisted"
    thumbnail: bool = True
    profile: Optional[str] = None


def _action_items(
    store: Any,
    handles: list[str],
    *,
    docs_only: bool = False,
    youtube_only: bool = True,
):
    """Resolve + validate handles for a destructive action (400 on bad input).

    Removing from the corpus alone is source-agnostic; deleting videos or
    transferring them is YouTube-only.
    """
    from webux.corpus_browser import transfer

    try:
        items = transfer.resolve_selection(store, handles)
        if youtube_only:
            transfer.require_youtube(items, docs_only=docs_only)
        elif not items:
            raise transfer.TransferError("No items selected.")
    except transfer.TransferError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return items


@router.post("/remove")
def start_remove(
    req: _RemoveRequest,
    background_tasks: BackgroundTasks,
    profile: Optional[str] = Query(None, description="Profile/persona to act on"),
):
    """Delete selected documents/pool rows, optionally from YouTube as well.

    ``delete_youtube=false`` only touches the corpus. ``delete_youtube=true``
    permanently deletes the videos from the browsing profile's channel first,
    then removes them from the corpus. Runs as a job because a batch of
    deletions can outlive a request.
    """
    resolved = profile or req.profile
    if not req.handles:
        raise HTTPException(status_code=400, detail="No handles provided.")
    backend = _backend_factory(resolved)
    items = _action_items(
        backend["store"], req.handles, youtube_only=bool(req.delete_youtube)
    )
    payload = {
        "handles": req.handles,
        "delete_youtube": bool(req.delete_youtube),
        "profile": backend["profile"],
        "count": len(items),
    }
    job_id = _new_job("remove", payload)
    background_tasks.add_task(_run_remove_job, job_id)
    return {
        "job_id": job_id,
        "status": "running",
        "count": len(items),
        "delete_youtube": payload["delete_youtube"],
    }


@router.get("/remove/status/{job_id}")
def remove_status(job_id: str):
    return _job_response(job_id)


def _run_remove_job(job_id: str) -> None:
    from webux.corpus_browser import transfer

    payload = (_get_job(job_id) or {}).get("payload", {})
    profile = payload.get("profile")
    last: dict[str, Any] = {"result": None}

    def _progress(result: dict) -> None:
        last["result"] = result
        _update_job(job_id, result=result)

    try:
        backend = _backend_factory(profile)
        items = transfer.resolve_selection(
            backend["store"], list(payload.get("handles") or [])
        )
        result = transfer.remove_items(
            backend["store"],
            items,
            source_profile=backend["profile"],
            delete_youtube=bool(payload.get("delete_youtube")),
            on_update=_progress,
        )
        _update_job(job_id, status="done", result=result, finished_at=_now_iso())
    except transfer.QuotaExceeded as exc:
        _update_job(
            job_id,
            status="error",
            error={"type": "quota_exceeded", "message": str(exc), "quota_reset_at": None},
            result=last["result"],
        )
    except Exception as exc:
        logger.exception("corpus_browser_remove_job_failed", job_id=job_id)
        _update_job(job_id, status="error", error=_map_error(exc), result=last["result"])


@router.post("/transfer")
def start_transfer(
    req: _TransferRequest,
    background_tasks: BackgroundTasks,
    profile: Optional[str] = Query(None, description="Source profile/persona"),
):
    """Copy selected videos (and optionally their corpus entry) to another
    profile's YouTube channel.

    Modes: ``video`` uploads only, ``video+corpus`` also reproduces the corpus
    document in the destination DB, ``full`` additionally deletes the source
    video and corpus document once the destination is verified. Every copy is
    rolled back if upload/copy/verification fails.
    """
    from webux.corpus_browser import transfer

    resolved = profile or req.profile
    if not req.handles:
        raise HTTPException(status_code=400, detail="No handles provided.")
    if req.mode not in transfer.MODES:
        raise HTTPException(status_code=400, detail=f"Unknown mode: {req.mode}")
    if req.privacy not in transfer.PRIVACY_CHOICES:
        raise HTTPException(status_code=400, detail=f"Unknown privacy: {req.privacy}")

    dest_profile = _validated_profile(req.to_profile)
    if not dest_profile:
        raise HTTPException(status_code=400, detail="Destination profile is required.")
    source_backend = _backend_factory(resolved)
    if dest_profile == source_backend["profile"]:
        raise HTTPException(
            status_code=400,
            detail="Destination profile must differ from the source profile.",
        )
    items = _action_items(source_backend["store"], req.handles, docs_only=True)
    try:
        dest_channel = transfer.destination_channel(dest_profile)
        # Two personas may share one YouTube channel (e.g. a spin-off profile).
        # Copying to the same channel would only duplicate the video there.
        source_channel = transfer.destination_channel(source_backend["profile"])
    except transfer.TransferError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if dest_channel == source_channel:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Profile '{dest_profile}' publishes to the same YouTube channel "
                f"({dest_channel}) as '{source_backend['profile']}'."
            ),
        )

    payload = {
        "handles": req.handles,
        "to_profile": dest_profile,
        "mode": req.mode,
        "privacy": req.privacy,
        "thumbnail": bool(req.thumbnail),
        "profile": source_backend["profile"],
        "count": len(items),
        "dest_channel_id": dest_channel,
        "source_channel_id": source_channel,
    }
    job_id = _new_job("transfer", payload)
    background_tasks.add_task(_run_transfer_job, job_id)
    return {
        "job_id": job_id,
        "status": "running",
        "count": len(items),
        "mode": req.mode,
        "destination_channel": dest_channel,
    }


@router.get("/transfer/status/{job_id}")
def transfer_status(job_id: str):
    return _job_response(job_id)


def _run_transfer_job(job_id: str) -> None:
    from webux.corpus_browser import transfer

    payload = (_get_job(job_id) or {}).get("payload", {})
    source_profile = payload.get("profile")
    dest_profile = payload.get("to_profile")
    mode = payload.get("mode", "video+corpus")
    last: dict[str, Any] = {"result": None}

    def _progress(result: dict) -> None:
        last["result"] = result
        _update_job(job_id, result=result)

    try:
        source_backend = _backend_factory(source_profile)
        items = transfer.resolve_selection(
            source_backend["store"], list(payload.get("handles") or [])
        )
        dest_channel_id = transfer.preflight(
            items,
            source_profile=source_backend["profile"],
            dest_profile=dest_profile,
            mode=mode,
        )
        dest_backend = _backend_factory(dest_profile)
        result = transfer.transfer_items(
            items,
            source_profile=source_backend["profile"],
            source_config=source_backend["config"],
            source_store=source_backend["store"],
            dest_profile=dest_profile,
            dest_store=dest_backend["store"],
            dest_channel_id=dest_channel_id,
            mode=mode,
            privacy=payload.get("privacy", "unlisted"),
            copy_thumbnail=bool(payload.get("thumbnail", True)),
            on_update=_progress,
        )
        _update_job(job_id, status="done", result=result, finished_at=_now_iso())
    except transfer.QuotaExceeded as exc:
        _update_job(
            job_id,
            status="error",
            error={"type": "quota_exceeded", "message": str(exc), "quota_reset_at": None},
            result=last["result"],
        )
    except transfer.TransferError as exc:
        _update_job(
            job_id,
            status="error",
            error={"type": "preflight", "message": str(exc)},
            result=last["result"],
        )
    except Exception as exc:
        logger.exception("corpus_browser_transfer_job_failed", job_id=job_id)
        _update_job(job_id, status="error", error=_map_error(exc), result=last["result"])


_HTML = (Path(__file__).parent / "frontend.html").read_text(encoding="utf-8")


def register(config: dict) -> WebuxPluginManifest:
    from common.webux.base import WebuxPluginManifest
    del config
    return WebuxPluginManifest(
        name="corpus_browser",
        tab_label="Corpus Browser",
        tab_icon="🔍",
        api_router=router,
        frontend_html=_HTML,
        order=20,
        lazy=True,
        group="Observe",
    )