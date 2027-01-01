from __future__ import annotations

import json
from pathlib import Path

import click

from commands.base import CommandManifest
from commands.slideshow.builder import (
    DEFAULT_FIT,
    DEFAULT_FPS,
    DEFAULT_IMAGE_DURATION,
    FIT_MODES,
    normalize_aspect,
    parse_durations,
)
from common.media.text_overlay import TextOverlayConfig

_POSITIONS = [
    "top-left",
    "top-center",
    "top-right",
    "middle-left",
    "middle-center",
    "middle-right",
    "bottom-left",
    "bottom-center",
    "bottom-right",
]


def _overlay_defaults() -> dict:
    """YT Thumbnail overlay defaults: profile publish panel, then image config."""
    pub: dict = {}
    image_cfg: dict = {}
    try:
        from common.core.config import load_tool_config

        cfg = load_tool_config("youtube") or {}
        pub = ((cfg.get("youtube") or {}).get("publish") or {}) if isinstance(cfg, dict) else {}
        img = load_tool_config("image") or {}
        image_cfg = img.get("overlay", {}) if isinstance(img, dict) else {}
        if not isinstance(image_cfg, dict):
            image_cfg = {}
    except Exception:
        pass

    def pick(pub_key: str, img_key: str, default=""):
        value = pub.get(pub_key)
        if value in (None, "", 0):
            value = image_cfg.get(img_key, default)
        return value if value not in (None, "") else default

    def _as_int(value) -> int | None:
        if value in (None, ""):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    vpos = image_cfg.get("vpos", "bottom") or "bottom"
    hpos = image_cfg.get("hpos", "center") or "center"

    def _legacy_shift(value: int | None) -> int:
        """Keep an old single positive bottom offset from hiding the overlay
        on tall frames (it was tuned for 16:9 thumbnails)."""
        if not value:
            return 0
        if vpos == "bottom" and value > 0:
            return 0
        if vpos == "top" and value < 0:
            return 0
        return value

    def offset_default(pub_key: str, legacy_pub_key: str, img_key: str, legacy_img_key: str) -> int:
        if pub_key in pub:
            value = _as_int(pub.get(pub_key))
            if value is not None:
                return value
        legacy = _as_int(pub.get(legacy_pub_key))
        if legacy:
            return _legacy_shift(legacy)
        if img_key in image_cfg:
            value = _as_int(image_cfg.get(img_key))
            if value is not None:
                return value
        legacy = _as_int(image_cfg.get(legacy_img_key))
        if legacy:
            return _legacy_shift(legacy)
        return 0
    return {
        "font": str(image_cfg.get("font") or "Tomorrow"),
        "position": f"{vpos}-{hpos}",
        "size": str(image_cfg.get("size") or "fit"),
        "fg": str(pick("thumbnail_overlay_fg", "fg", "blue")),
        "bg": str(pick("thumbnail_overlay_bg", "bg", "light green")),
        "effect": str(pick("thumbnail_overlay_effect", "effect", "band")),
        "style": str(image_cfg.get("style") or "normal"),
        "band_size": int(pick("thumbnail_overlay_band_size", "band_size", 8) or 8),
        "size_pct": float(pick("thumbnail_overlay_size_pct", "size_pct", 100) or 100),
        "offset_text": offset_default(
            "thumbnail_overlay_offset_text", "thumbnail_overlay_offset",
            "offset_text_pct", "offset_pct",
        ),
        "offset_band": offset_default(
            "thumbnail_overlay_offset_band", "thumbnail_overlay_offset",
            "offset_band_pct", "offset_pct",
        ),
    }


def register(plugin_manifests: dict) -> CommandManifest:
    @click.command("slideshow")
    @click.argument("images", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False))
    @click.option("--audio", "-a", type=click.Path(exists=True, dir_okay=False), default=None,
                  help="Voice track (or any audio) driving the clip duration")
    @click.option("--output", "-o", type=click.Path(), default=None,
                  help="Output MP4 path (default: <audio or first image stem>_slideshow.mp4)")
    @click.option("--aspect", default="16:9", show_default=True,
                  help="Output format: 16:9 (1920x1080) or 9:16 (1080x1920)")
    @click.option("--fit", type=click.Choice(FIT_MODES), default=DEFAULT_FIT, show_default=True,
                  help="How to fit mismatched images: resize (stretch), crop (cover+centre) or pad (black bands)")
    @click.option("--durations", default=None,
                  help="Per-image durations in seconds, comma-separated (e.g. 2,3,2.5); one value repeats")
    @click.option("--duration", type=float, default=DEFAULT_IMAGE_DURATION, show_default=True,
                  help="Default duration per image when no audio track is given")
    @click.option("--fps", type=int, default=DEFAULT_FPS, show_default=True, help="Output frame rate")
    @click.option("--overlay-title", "-T", default="", help="Text to overlay on every slide")
    @click.option("--overlay-subtitle", default="", help="Optional smaller top-centred subtitle")
    @click.option("--overlay-position", type=click.Choice(_POSITIONS), default=None,
                  help="Overlay position (default: image config / bottom-center)")
    @click.option("--overlay-font", default=None, help="Overlay font family (default from image config)")
    @click.option("--overlay-size", default=None, help="Font size: integer or 'fit'")
    @click.option("--overlay-fg", default=None, help="Text color name/hex")
    @click.option("--overlay-bg", default=None, help="Background effect color name/hex or 'none'")
    @click.option("--overlay-effect", type=click.Choice(["none", "box", "shadow", "band"]), default=None,
                  help="Background effect")
    @click.option("--overlay-style", type=click.Choice(["normal", "bold", "italic", "bold-italic"]), default=None,
                  help="Font style")
    @click.option("--overlay-band-size", type=int, default=None, help="Band height as %% of height")
    @click.option("--overlay-size-pct", type=float, default=None, help="Font size multiplier (100 = unchanged)")
    @click.option("--overlay-offset", type=int, default=None,
                  help="Legacy: shift both text and band by %% of height (+ down, - up)")
    @click.option("--overlay-offset-text", type=int, default=None,
                  help="Shift overlay text by %% of height relative to default (negative = up, 0 = default)")
    @click.option("--overlay-offset-band", type=int, default=None,
                  help="Shift overlay band by %% of height relative to default (negative = up, 0 = default)")
    @click.option("--format", "-F", "fmt", type=click.Choice(["text", "json"]), default="text",
                  show_default=True, help="Output format")
    def slideshow_cmd(
        images,
        audio,
        output,
        aspect,
        fit,
        durations,
        duration,
        fps,
        overlay_title,
        overlay_subtitle,
        overlay_position,
        overlay_font,
        overlay_size,
        overlay_fg,
        overlay_bg,
        overlay_effect,
        overlay_style,
        overlay_band_size,
        overlay_size_pct,
        overlay_offset,
        overlay_offset_text,
        overlay_offset_band,
        fmt,
    ):
        """Build a short slideshow video from IMAGES and an optional voice track.

        Images share the voice-track duration equally by default; use
        --durations to set each image length. Mismatched images are stretched
        (resize), centre-cropped (crop) or centred with black bands (pad). An
        optional YT-Thumbnail-style text overlay is burned onto every slide.
        """
        from commands.slideshow.builder import build_slideshow

        try:
            aspect = normalize_aspect(aspect)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="--aspect")
        if fps <= 0:
            raise click.BadParameter("fps must be greater than 0", param_hint="--fps")
        try:
            parsed_durations = parse_durations(durations)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="--durations")

        defaults = _overlay_defaults()
        position = overlay_position or defaults["position"]
        vpos, hpos = position.split("-")
        overlay_cfg = TextOverlayConfig(
            enabled=bool((overlay_title or "").strip()),
            text=overlay_title or "",
            vpos=vpos,
            hpos=hpos,
            size=str(overlay_size or defaults["size"]),
            fg=overlay_fg or defaults["fg"],
            bg=overlay_bg or defaults["bg"],
            effect=overlay_effect or defaults["effect"],
            style=overlay_style or defaults["style"],
            band_size=overlay_band_size if overlay_band_size is not None else defaults["band_size"],
            size_pct=overlay_size_pct if overlay_size_pct is not None else defaults["size_pct"],
            offset_text_pct=(
                overlay_offset_text if overlay_offset_text is not None
                else (overlay_offset if overlay_offset is not None else defaults["offset_text"])
            ),
            offset_band_pct=(
                overlay_offset_band if overlay_offset_band is not None
                else (overlay_offset if overlay_offset is not None else defaults["offset_band"])
            ),
        )
        title = (overlay_title or "").strip()
        subtitle = (overlay_subtitle or "").strip()
        if subtitle and not title:
            raise click.UsageError("--overlay-subtitle requires --overlay-title")

        image_paths = [Path(p).resolve() for p in images]
        if output is None:
            if audio:
                stem = Path(audio).stem
                out_path = Path(audio).resolve().parent / f"{stem}_slideshow.mp4"
            else:
                out_path = image_paths[0].parent / f"{image_paths[0].stem}_slideshow.mp4"
        else:
            out_path = Path(output).resolve()

        click.echo(
            f"Building slideshow from {len(image_paths)} image(s) [{aspect}, fit={fit}] …",
            err=True,
        )
        try:
            info = build_slideshow(
                image_paths,
                out_path,
                audio=audio,
                aspect=aspect,
                fit=fit,
                durations=parsed_durations,
                default_each=duration,
                fps=fps,
                overlay=overlay_cfg,
                font_family=overlay_font or defaults["font"],
                font_style=overlay_style or defaults["style"],
                subtitle=subtitle,
            )
        except Exception as exc:  # noqa: BLE001 - converted into an actionable CLI error
            raise click.ClickException(str(exc)) from exc

        click.echo(
            f"Wrote {info['path']} ({info['width']}x{info['height']}, "
            f"{info['duration_secs']}s, {info['images']} image(s))",
            err=True,
        )
        if fmt == "json":
            click.echo(json.dumps(info))
        else:
            click.echo(info["path"])

    return CommandManifest(name="slideshow", click_command=slideshow_cmd)
