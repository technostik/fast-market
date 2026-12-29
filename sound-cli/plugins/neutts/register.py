from __future__ import annotations

from plugins.base import PluginManifest
from plugins.neutts.plugin import NeuTTSPlugin


def register(config: dict) -> PluginManifest:
    return PluginManifest(
        name="neutts",
        engine_class=NeuTTSPlugin,
        cli_options={},
        api_router=None,
    )
