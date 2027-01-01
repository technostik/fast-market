"""Thin wrapper around the shared overlay renderer (``common.media.text_overlay``).

The pure Pillow implementation lives in fast-market ``common`` so image-cli and
video-cli render identical text overlays (YT Thumbnail style).
"""

from __future__ import annotations

from common.media.text_overlay import (
    _block_metrics,
    _draw_band,
    _find_font_file,
    _fit_font_size,
    _fontconfig_path,
    _SUBTITLE_SIZE_RATIO,
    _variant_family,
    _warn_font_missing,
    _wrap_text,
    apply_text_overlay,
    load_font,
    resolve_color,
    resolve_font_path,
)

__all__ = [
    "apply_text_overlay",
    "load_font",
    "resolve_color",
    "resolve_font_path",
]
