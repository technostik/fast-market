"""Slideshow builder: fit images, apply the shared text overlay, encode with ffmpeg."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable, Sequence

from PIL import Image

from common.media.text_overlay import TextOverlayConfig, apply_text_overlay

ASPECTS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
}
# Accept the "16x9" spelling too (normalised by the CLI).
ASPECT_ALIASES = {
    "16x9": "16:9",
    "9x16": "9:16",
    "portrait": "9:16",
    "landscape": "16:9",
}

FIT_MODES = ("resize", "crop", "pad")
DEFAULT_FIT = "resize"
DEFAULT_FPS = 30
DEFAULT_IMAGE_DURATION = 3.0


def normalize_aspect(value: str) -> str:
    key = (value or "").strip().lower()
    key = ASPECT_ALIASES.get(key, key)
    if key not in ASPECTS:
        raise ValueError(f"Unsupported aspect {value!r}; expected 16:9 or 9:16")
    return key


def resolve_canvas(value: str) -> tuple[int, int]:
    return ASPECTS[normalize_aspect(value)]


def fit_image(image: Image.Image, size: tuple[int, int], fit: str = DEFAULT_FIT) -> Image.Image:
    """Return ``image`` adapted to exactly ``size`` using the requested fit mode."""
    if fit not in FIT_MODES:
        raise ValueError(f"Unknown fit mode {fit!r}; expected one of {', '.join(FIT_MODES)}")
    target_w, target_h = size
    img = image.convert("RGB")
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        raise ValueError("Image has no pixels")

    if fit == "resize":
        # Stretch to the exact frame (historical default; may distort).
        if img.size == size:
            return img
        return img.resize(size, Image.LANCZOS)

    if fit == "crop":
        # Uniform scale to cover, then centre-crop.
        scale = max(target_w / src_w, target_h / src_h)
        new_w = max(target_w, int(round(src_w * scale)))
        new_h = max(target_h, int(round(src_h * scale)))
        resized = img.resize((new_w, new_h), Image.LANCZOS)
        left = (new_w - target_w) // 2
        top = (new_h - target_h) // 2
        return resized.crop((left, top, left + target_w, top + target_h))

    # pad: uniform scale to fit inside, centred on a black canvas.
    scale = min(target_w / src_w, target_h / src_h)
    new_w = max(1, int(round(src_w * scale)))
    new_h = max(1, int(round(src_h * scale)))
    resized = img.resize((new_w, new_h), Image.LANCZOS)
    canvas = Image.new("RGB", size, (0, 0, 0))
    canvas.paste(resized, ((target_w - new_w) // 2, (target_h - new_h) // 2))
    return canvas


def parse_durations(raw: str | Sequence[float] | None) -> list[float] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        parts = [part.strip() for part in text.replace(";", ",").split(",")]
        try:
            values = [float(part) for part in parts if part]
        except ValueError as exc:
            raise ValueError(f"Invalid durations list {raw!r}; expected comma-separated seconds") from exc
    else:
        values = [float(v) for v in raw]
    if not values:
        return None
    if any(v <= 0 for v in values):
        raise ValueError("Every image duration must be greater than 0 seconds")
    return values


def allocate_durations(
    count: int,
    *,
    total: float | None = None,
    durations: Sequence[float] | None = None,
    default_each: float = DEFAULT_IMAGE_DURATION,
) -> tuple[list[float], float]:
    """Compute one duration per image and the resulting total clip length.

    * ``total`` (voice-track length) wins: equal split by default.
    * Explicit ``durations`` are honoured. When they do not sum to ``total`` the
      last image is extended (sum too short) or the tail is trimmed (sum too
      long), so picture and voice always end together.
    * Without ``total`` the total is the sum of the durations (or ``count *
      default_each`` when none are given).
    """
    if count <= 0:
        raise ValueError("At least one image is required")
    if total is not None and total <= 0:
        raise ValueError("Total duration must be greater than 0 seconds")

    if durations is not None:
        values = [float(v) for v in durations]
        if any(v <= 0 for v in values):
            raise ValueError("Every image duration must be greater than 0 seconds")
        if len(values) == 1 and count > 1:
            values = values * count
        if len(values) != count:
            raise ValueError(
                f"Expected {count} durations (one per image) or a single uniform "
                f"duration, got {len(values)}"
            )
        if total is None:
            total = float(sum(values))
            return values, total
        delta = total - sum(values)
        if delta > 0:
            values[-1] += delta
        elif delta < 0:
            excess = -delta
            index = len(values) - 1
            while excess > 1e-9 and index >= 0:
                cut = min(values[index], excess)
                values[index] -= cut
                excess -= cut
                index -= 1
        return [max(0.0, v) for v in values], float(total)

    if total is None:
        each = float(default_each)
        values = [each] * count
        return values, each * count

    base = total / count
    values = [base] * count
    # Make the last image absorb floating-point drift.
    values[-1] = total - base * (count - 1)
    return values, float(total)


def probe_duration(path: str | Path) -> float | None:
    """Return a media file duration in seconds via ffprobe, or None."""
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip().splitlines()
    if not text:
        return None
    try:
        value = float(text[-1])
    except ValueError:
        return None
    return value if value > 0 else None


def _concat_list(slide_paths: Sequence[Path], durations: Sequence[float]) -> str:
    lines = ["ffconcat version 1.0"]
    for path, duration in zip(slide_paths, durations):
        lines.append(f"file '{path.name}'")
        lines.append(f"duration {duration:.6f}")
    if slide_paths:
        # The concat demuxer ignores the final duration unless the last file is
        # listed one more time.
        lines.append(f"file '{slide_paths[-1].name}'")
    return "\n".join(lines) + "\n"


def build_slideshow(
    images: Sequence[str | Path],
    output: str | Path,
    *,
    audio: str | Path | None = None,
    aspect: str = "16:9",
    fit: str = DEFAULT_FIT,
    durations: Sequence[float] | None = None,
    total_duration: float | None = None,
    default_each: float = DEFAULT_IMAGE_DURATION,
    fps: int = DEFAULT_FPS,
    overlay: TextOverlayConfig | None = None,
    font_family: str = "Tomorrow",
    font_style: str | None = None,
    subtitle: str = "",
) -> dict[str, Any]:
    """Render a still-image slideshow clip with an optional voice track/overlay.

    Returns ``{path, duration_secs, width, height, aspect, images, durations}``.
    """
    image_paths = [Path(p).expanduser().resolve() for p in images]
    if not image_paths:
        raise ValueError("At least one image is required")
    for path in image_paths:
        if not path.is_file():
            raise FileNotFoundError(f"Image not found: {path}")

    out_path = Path(output).expanduser().resolve()
    if not out_path.parent.exists():
        raise FileNotFoundError(f"Output directory does not exist: {out_path.parent}")

    audio_path: Path | None = None
    total = total_duration
    if audio is not None:
        audio_path = Path(audio).expanduser().resolve()
        if not audio_path.is_file():
            raise FileNotFoundError(f"Audio track not found: {audio_path}")
        probed = probe_duration(audio_path)
        if probed is None:
            raise RuntimeError(f"Could not read the audio duration: {audio_path}")
        total = probed

    slide_durations, total = allocate_durations(
        len(image_paths),
        total=total,
        durations=durations,
        default_each=default_each,
    )
    # Drop zero-length tail slides produced by trimming a too-long duration list.
    pairs = [(p, d) for p, d in zip(image_paths, slide_durations) if d > 1e-6]
    if not pairs:
        raise ValueError("The duration list leaves no time for any image")

    canvas = resolve_canvas(aspect)
    width, height = canvas
    effective_overlay = overlay if (overlay and overlay.enabled and overlay.text) else None
    effective_style = font_style or (overlay.style if overlay else "normal")

    with tempfile.TemporaryDirectory(prefix=".slideshow-", dir=str(out_path.parent)) as tmp:
        tmp_dir = Path(tmp)
        slide_paths: list[Path] = []
        for index, (image_path, _duration) in enumerate(pairs):
            with Image.open(image_path) as src:
                slide = fit_image(src, canvas, fit)
            if effective_overlay is not None:
                slide = apply_text_overlay(
                    slide,
                    effective_overlay,
                    font_family=font_family,
                    font_style=effective_style,
                    subtitle=subtitle or "",
                    clamp=True,
                ).convert("RGB")
            slide_path = tmp_dir / f"slide_{index:04d}.png"
            slide.save(slide_path, format="PNG")
            slide_paths.append(slide_path)

        concat_path = tmp_dir / "slides.txt"
        concat_path.write_text(
            _concat_list(slide_paths, [d for _p, d in pairs]), encoding="utf-8"
        )

        cmd: list[str] = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_path),
        ]
        if audio_path is not None:
            cmd += ["-i", str(audio_path)]
        cmd += [
            "-vf",
            f"fps={int(fps)},format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
        ]
        if audio_path is not None:
            cmd += ["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"]
        else:
            cmd += ["-t", f"{total:.6f}"]
        cmd += ["-movflags", "+faststart", str(out_path)]

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        except FileNotFoundError as exc:
            raise RuntimeError("ffmpeg is not installed or not in PATH") from exc
        if proc.returncode != 0:
            tail = (proc.stderr or "").strip()[-1200:]
            raise RuntimeError(f"ffmpeg slideshow failed (exit {proc.returncode}): {tail}")

    if not out_path.is_file():
        raise RuntimeError(f"ffmpeg produced no output: {out_path}")

    probed_out = probe_duration(out_path)
    return {
        "path": str(out_path),
        "duration_secs": round(probed_out or total, 3),
        "width": width,
        "height": height,
        "aspect": normalize_aspect(aspect),
        "images": len(pairs),
        "durations": [round(d, 3) for _p, d in pairs],
    }
