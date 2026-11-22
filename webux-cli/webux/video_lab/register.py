from __future__ import annotations

from pathlib import Path

from common.webux.base import WebuxPluginManifest
from webux.video_lab.plugin import _is_busy, router


def register(config: dict) -> WebuxPluginManifest:
    del config
    html = (Path(__file__).parent / "frontend.html").read_text(encoding="utf-8")
    return WebuxPluginManifest(
        name="video_lab",
        tab_label="Video Lab",
        tab_icon="🎬",
        api_router=router,
        frontend_html=html,
        order=78,
        lazy=True,
        group="More",
        busy_check=_is_busy,
    )
