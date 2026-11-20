from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter()

# Cache for quota data
_quota_cache: dict[str, Any] = {}
_cache_timestamp: float = 0
CACHE_TTL = 30  # seconds


def _run_ccusage() -> dict[str, Any]:
    """Run npx ccusage@latest --json and return parsed result."""
    try:
        result = subprocess.run(
            ["npx", "ccusage@latest", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return {"error": f"ccusage failed: {result.stderr}"}
        return json.loads(result.stdout)
    except Exception as e:
        return {"error": f"ccusage exception: {str(e)}"}


def _run_opencode_quota_show() -> dict[str, Any]:
    """Run npx -y @slkiser/opencode-quota@latest show --json and return parsed result."""
    try:
        result = subprocess.run(
            ["npx", "-y", "@slkiser/opencode-quota@latest", "show", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return {"error": f"opencode-quota failed: {result.stderr}"}
        return json.loads(result.stdout)
    except Exception as e:
        return {"error": f"opencode-quota exception: {str(e)}"}


def _fetch_quota_data() -> dict[str, Any]:
    """Fetch quota data, using cache if fresh."""
    global _quota_cache, _cache_timestamp
    import time
    now = time.time()
    if now - _cache_timestamp < CACHE_TTL and _quota_cache:
        return _quota_cache
    # Try ccusage first, fall back to opencode-quota
    data = _run_ccusage()
    if "error" in data:
        data = _run_opencode_quota_show()
    _quota_cache = data
    _cache_timestamp = now
    return data


@router.get("/data")
async def get_usage_data() -> dict[str, Any]:
    """Get quota usage data from ccusage or opencode-quota."""
    data = _fetch_quota_data()
    if "error" in data:
        raise HTTPException(status_code=502, detail=data["error"])
    return data


@router.get("/summary")
async def get_usage_summary() -> dict[str, Any]:
    """Get a summary of quota usage with daily/weekly stats."""
    data = _fetch_quota_data()
    if "error" in data:
        raise HTTPException(status_code=502, detail=data["error"])

    # Parse the data to extract LLM usage stats
    # ccusage format typically has: usage, models, daily, weekly, etc.
    # opencode-quota format may differ
    summary = _parse_quota_summary(data)
    return summary


def _parse_quota_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Parse quota data into a summary format."""
    # Handle ccusage format (has 'daily' list and 'totals' dict)
    if "daily" in data and isinstance(data["daily"], list):
        daily_entries = data["daily"]
        totals = data.get("totals", {})

        # Extract model usage from modelBreakdowns across all daily entries
        model_usage: dict[str, int] = {}  # model_name -> total tokens used
        model_names: set[str] = set()
        total_daily_tokens = 0
        total_weekly_tokens = 0

        for entry in daily_entries:
            # Add entry-level totals if present
            if isinstance(entry, dict):
                entry_tokens = entry.get("totalTokens") or entry.get("outputTokens") or 0
                if isinstance(entry_tokens, (int, float)):
                    total_daily_tokens += entry_tokens

                # Sum up model breakdown tokens and collect model names
                model_breakdowns = entry.get("modelBreakdowns") or []
                if isinstance(model_breakdowns, list):
                    for mb in model_breakdowns:
                        if isinstance(mb, dict):
                            model_name = mb.get("modelName", "")
                            tokens = mb.get("outputTokens") or mb.get("tokens") or 0
                            if isinstance(tokens, (int, float)) and model_name:
                                model_usage[model_name] = model_usage.get(model_name, 0) + tokens
                                model_names.add(model_name)

        # Find the most used model
        most_used_model = ""
        most_used_tokens = 0
        if model_usage:
            most_used_model = max(model_usage, key=model_usage.get)
            most_used_tokens = model_usage[most_used_model]

        # Calculate weekly from totals if available
        if isinstance(totals, dict):
            total_weekly_tokens = totals.get("totalTokens") or totals.get("outputTokens") or 0

        # Build model list with per-model daily totals
        models_list = []
        for model_name in sorted(model_names):
            daily_for_model = model_usage.get(model_name, 0)
            models_list.append({
                "name": model_name,
                "daily_tokens": daily_for_model,
                "weekly_tokens": 0,  # Will be calculated per-model if needed
                "usage": daily_for_model,
            })

        return {
            "most_used": {
                "name": most_used_model,
                "daily_tokens": most_used_tokens,
                "weekly_tokens": total_weekly_tokens,
                "usage": most_used_tokens,
            },
            "total_daily": total_daily_tokens,
            "total_weekly": total_weekly_tokens,
            "models": models_list,  # Added: list of models with their daily totals
            "raw": data,
        }

    # Handle opencode-quota format
    if "quotas" in data or "usage" in data:
        # Try to extract model info
        quotas = data.get("quotas", data.get("usage", {}))
        most_used = {}
        total_daily = 0
        total_weekly = 0

        # Navigate the structure - this depends on the actual output format
        # We'll do our best to extract relevant info
        return {
            "most_used": most_used,
            "total_daily": total_daily,
            "total_weekly": total_weekly,
            "raw": data,
        }

    return {
        "most_used": {},
        "total_daily": 0,
        "total_weekly": 0,
        "raw": data,
        "models": [],  # Added empty models list for consistency
    }