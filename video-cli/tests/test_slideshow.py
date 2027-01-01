"""Tests for the `video slideshow` command (images + optional voice track)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent.parent))

from commands.slideshow.builder import (
    allocate_durations,
    build_slideshow,
    fit_image,
    parse_durations,
)
from commands.slideshow.register import register


def _probe(path: Path) -> tuple[int, int, float]:
    out = subprocess.check_output(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_streams", "-show_format", str(path)],
        text=True,
    )
    data = json.loads(out)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    return int(video["width"]), int(video["height"]), float(data["format"]["duration"])


def _image(path: Path, size: tuple[int, int], color=(200, 40, 40)) -> Path:
    Image.new("RGB", size, color).save(path)
    return path


def _audio(path: Path, duration: float = 1.5) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={duration}",
         "-c:a", "pcm_s16le", str(path)],
        check=True,
    )
    return path


# ── geometry / timing ───────────────────────────────────────────────────────


def test_fit_resize_stretches_and_crop_covers_and_pad_adds_bands():
    img = Image.new("RGB", (400, 200), (10, 20, 30))
    assert fit_image(img, (300, 300), "resize").size == (300, 300)
    assert fit_image(img, (300, 300), "crop").size == (300, 300)
    padded = fit_image(img, (300, 300), "pad")
    assert padded.size == (300, 300)
    # 400x200 fits 300 wide -> 300x150, leaving 75px black above and below.
    assert padded.getpixel((150, 10)) == (0, 0, 0)
    assert padded.getpixel((150, 150)) == (10, 20, 30)
    cropped = fit_image(img, (300, 300), "crop")
    # Cover scales to 600x300 then centre-crops: solid colour stays.
    assert cropped.getpixel((150, 150)) == (10, 20, 30)


def test_fit_rejects_unknown_mode():
    with pytest.raises(ValueError):
        fit_image(Image.new("RGB", (10, 10)), (20, 20), "stretch")


def test_allocate_equal_split_uses_audio_total():
    durations, total = allocate_durations(4, total=10.0)
    assert total == 10.0
    assert sum(durations) == pytest.approx(10.0)
    assert durations == [2.5, 2.5, 2.5, 2.5]


def test_allocate_explicit_durations_extend_last_or_trim_tail():
    extended, total = allocate_durations(2, total=5.0, durations=[1.0, 2.0])
    assert total == 5.0
    assert extended == [1.0, 4.0]

    trimmed, _ = allocate_durations(3, total=4.0, durations=[2.0, 2.0, 2.0])
    assert sum(trimmed) == pytest.approx(4.0)
    assert trimmed == [2.0, 2.0, 0.0]

    # Trim only the tail: earlier slides keep their duration.
    trimmed2, _ = allocate_durations(2, total=1.5, durations=[1.0, 2.0])
    assert trimmed2 == [1.0, 0.5]


def test_allocate_without_audio_uses_default_or_sum():
    durations, total = allocate_durations(3, default_each=2.0)
    assert durations == [2.0, 2.0, 2.0]
    assert total == 6.0

    durations, total = allocate_durations(2, durations=[1.0, 4.0])
    assert durations == [1.0, 4.0]
    assert total == 5.0


def test_allocate_rejects_bad_values():
    with pytest.raises(ValueError):
        allocate_durations(0, total=3.0)
    with pytest.raises(ValueError):
        allocate_durations(2, total=3.0, durations=[1.0, 2.0, 3.0])
    with pytest.raises(ValueError):
        allocate_durations(2, total=3.0, durations=[1.0, 0.0])


def test_parse_durations_accepts_commas():
    assert parse_durations("2, 3.5 ;4") == [2.0, 3.5, 4.0]
    assert parse_durations("") is None
    with pytest.raises(ValueError):
        parse_durations("2,-1")


# ── build_slideshow / CLI ───────────────────────────────────────────────────


def test_build_slideshow_landscape_with_audio(tmp_path):
    a = _image(tmp_path / "a.png", (400, 200))
    b = _image(tmp_path / "b.png", (200, 400), (20, 200, 60))
    audio = _audio(tmp_path / "voice.wav", 2.0)
    out = tmp_path / "ad.mp4"

    info = build_slideshow([a, b], out, audio=audio, aspect="16:9", fit="resize")

    assert info["width"] == 1920 and info["height"] == 1080
    assert info["aspect"] == "16:9"
    assert info["durations"] == [1.0, 1.0]
    width, height, duration = _probe(out)
    assert (width, height) == (1920, 1080)
    assert 1.8 <= duration <= 2.2


def test_build_slideshow_portrait_pad_and_explicit_durations(tmp_path):
    a = _image(tmp_path / "a.png", (400, 200))
    b = _image(tmp_path / "b.png", (200, 400))
    audio = _audio(tmp_path / "voice.wav", 3.0)
    out = tmp_path / "ad.mp4"

    info = build_slideshow(
        [a, b], out, audio=audio, aspect="9:16", fit="pad", durations=[1.0, 2.0]
    )

    assert info["width"] == 1080 and info["height"] == 1920
    assert info["durations"] == [1.0, 2.0]
    width, height, duration = _probe(out)
    assert (width, height) == (1080, 1920)
    assert 2.8 <= duration <= 3.2


def test_build_slideshow_crop_and_overlay(tmp_path):
    a = _image(tmp_path / "a.jpg", (640, 360), (10, 10, 200))
    audio = _audio(tmp_path / "voice.wav", 1.0)
    out = tmp_path / "ad.mp4"

    from common.media.text_overlay import TextOverlayConfig

    overlay = TextOverlayConfig(
        enabled=True, text="Hello ad", vpos="bottom", hpos="center",
        size="fit", fg="white", bg="black", effect="band", style="bold",
    )
    info = build_slideshow(
        [a], out, audio=audio, aspect="16:9", fit="crop", overlay=overlay,
        font_family="DejaVuSans", subtitle="sub",
    )
    assert info["images"] == 1
    width, height, duration = _probe(out)
    assert (width, height) == (1920, 1080)
    assert 0.8 <= duration <= 1.2


def test_build_slideshow_silent_default_duration(tmp_path):
    a = _image(tmp_path / "a.png", (100, 100))
    out = tmp_path / "silent.mp4"
    info = build_slideshow([a], out, aspect="16:9", default_each=1.0)
    assert info["duration_secs"] == pytest.approx(1.0, abs=0.2)
    width, height, duration = _probe(out)
    assert (width, height) == (1920, 1080)
    assert 0.8 <= duration <= 1.2


def test_cli_slideshow_json_output(tmp_path):
    a = _image(tmp_path / "a.png", (300, 200))
    b = _image(tmp_path / "b.png", (200, 300))
    audio = _audio(tmp_path / "voice.wav", 2.0)
    out = tmp_path / "cli_ad.mp4"
    runner = CliRunner()
    cmd = register({}).click_command
    res = runner.invoke(cmd, [
        str(a), str(b), "--audio", str(audio), "--output", str(out),
        "--aspect", "9:16", "--fit", "crop",
        "--overlay-title", "Hello", "--overlay-subtitle", "World",
        "--overlay-position", "bottom-center", "--overlay-font", "DejaVuSans",
        "--overlay-fg", "white", "--overlay-bg", "black",
        "--overlay-effect", "band", "--overlay-style", "bold",
        "--overlay-offset-text", "-6", "--overlay-offset-band", "3",
        "--format", "json",
    ])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout.strip().splitlines()[-1])
    assert payload["path"] == str(out.resolve())
    assert payload["aspect"] == "9:16"
    assert payload["width"] == 1080 and payload["height"] == 1920
    assert out.is_file()


def test_cli_slideshow_accepts_positive_and_negative_offsets(tmp_path):
    a = _image(tmp_path / "a.png", (200, 100))
    out = tmp_path / "offsets.mp4"
    runner = CliRunner()
    cmd = register({}).click_command
    res = runner.invoke(cmd, [
        str(a), "--output", str(out), "--aspect", "16:9",
        "--overlay-title", "Hello", "--overlay-font", "DejaVuSans",
        "--overlay-effect", "band", "--overlay-bg", "black",
        "--overlay-offset-text", "2", "--overlay-offset-band", "-5",
        "--format", "json",
    ])
    assert res.exit_code == 0, res.output
    assert out.is_file()


def test_cli_slideshow_rejects_bad_aspect_and_subtitle_without_title(tmp_path):
    a = _image(tmp_path / "a.png", (100, 100))
    runner = CliRunner()
    cmd = register({}).click_command
    res = runner.invoke(cmd, [str(a), "--aspect", "4:3", "--format", "json"])
    assert res.exit_code != 0
    assert "aspect" in res.output.lower()
    res = runner.invoke(cmd, [str(a), "--overlay-subtitle", "only sub"])
    assert res.exit_code != 0
    assert "subtitle" in res.output.lower()


def test_bottom_overlay_with_offset_stays_visible_in_portrait_video(tmp_path):
    """Regression: the YT Thumbnail default offset (bottom + 5%) pushed the
    title completely below the 1080x1920 frame, so the final video showed no
    text at all."""
    from common.media.text_overlay import TextOverlayConfig

    a = _image(tmp_path / "a.png", (1080, 1920), (30, 30, 30))
    audio = _audio(tmp_path / "voice.wav", 1.0)
    out = tmp_path / "ad.mp4"
    overlay = TextOverlayConfig(
        enabled=True, text="https://technosophia.xyz", vpos="bottom",
        hpos="center", size="fit", fg="red", bg="black", effect="band",
        style="bold", band_size=33, size_pct=90.0, offset_pct=5,
    )
    build_slideshow(
        [a], out, audio=audio, aspect="9:16", fit="resize",
        overlay=overlay, font_family="DejaVuSans", font_style="bold",
    )
    frame_path = tmp_path / "frame.png"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-ss", "0.4",
         "-i", str(out), "-frames:v", "1", str(frame_path)],
        check=True,
    )
    frame = Image.open(frame_path).convert("RGB")
    px = frame.load()
    red = sum(
        1
        for y in range(frame.height)
        for x in range(frame.width)
        if px[x, y][0] > 150 and px[x, y][1] < 60 and px[x, y][2] < 60
    )
    assert red > 500, f"overlay title not visible in the final video (red pixels: {red})"
