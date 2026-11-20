from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi import APIRouter

from common.webux.base import WebuxPluginManifest
from .plugin import router as usage_router


def register(config: dict) -> WebuxPluginManifest:
    del config
    frontend_path = Path(__file__).parent / "frontend.html"
    frontend_html = frontend_path.read_text(encoding="utf-8") if frontend_path.exists() else ""
    return WebuxPluginManifest(
        name="usage",
        tab_label="Usage",
        tab_icon="📊",
        api_router=usage_router,
        frontend_html=frontend_html,
        order=55,
        lazy=True,
        group="Observe",
    )