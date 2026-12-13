from __future__ import annotations

from plugins.acemusic.plugin import AcemusicPlugin
from plugins.base import PluginManifest


def register(config: dict) -> PluginManifest:
    return PluginManifest(
        name="acemusic",
        engine_class=AcemusicPlugin,
        cli_options={},
        api_router=None,
    )
