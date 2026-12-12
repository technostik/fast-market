"""Tests for `video podcast` (audio merge -> silence removal -> background loop).

The integration cases generate tiny media with ffmpeg; no Whisper or Modal.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent.parent))

from commands.podcast.register import build_podcast, register  # noqa: E402


def _tone(path: Path, seconds: float, frequency: int = 440) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
            f"sine=frequency={frequency}:duration={seconds}",
            "-ac", "1", "-ar", "44100", str(path),
        ],
        check=True,
    )


def _silence(path: Path, seconds: float) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
            "anullsrc=r=44100:cl=mono", "-t", str(seconds), str(path),
        ],
        check=True,
    )


def _background(path: Path, seconds: float = 1.0, size: str = "160x90") -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
            f"color=c=black:s={size}:r=10:d={seconds}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )


def _duration(path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def test_build_podcast_removes_silence_and_loops_background(tmp_path: Path):
    tone1 = tmp_path / "tone1.wav"
    gap = tmp_path / "gap.wav"
    tone2 = tmp_path / "tone2.wav"
    background = tmp_path / "bg.mp4"
    _tone(tone1, 1.0)
    _silence(gap, 1.5)
    _tone(tone2, 1.0, frequency=660)
    _background(background)

    output = tmp_path / "podcast.mp4"
    result = CliRunner().invoke(
        register({}).click_command,
        [
            str(tone1), str(gap), str(tone2),
            "-o", str(output),
            "--background", str(background),
            "--threshold", "-40",
            "--min-silence-duration", "100",
        ],
    )

    assert result.exit_code == 0, result.output
    assert output.exists()
    # 3.5 s of input audio with ~1.4 s of silence cut, plus the kept 100 ms.
    assert 1.8 <= _duration(output) <= 3.0
    assert "Silence removed:" in result.output


def test_video_input_is_used_as_audio(tmp_path: Path):
    video = tmp_path / "obs.mp4"
    background = tmp_path / "bg.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=10:d=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(video),
        ],
        check=True,
    )
    _background(background)
    output = tmp_path / "podcast.mp4"

    result = CliRunner().invoke(
        register({}).click_command,
        [
            str(video),
            "-o", str(output),
            "--background", str(background),
            "--threshold", "-40",
        ],
    )

    assert result.exit_code == 0, result.output
    assert output.exists()
    assert 1.7 <= _duration(output) <= 2.3


def test_no_remove_silence_keeps_the_full_length(tmp_path: Path):
    tone = tmp_path / "tone.wav"
    background = tmp_path / "bg.mp4"
    _tone(tone, 1.0)
    _silence(tone.with_name("gap.wav"), 1.0)
    _background(background)
    output = tmp_path / "podcast.mp4"

    result = CliRunner().invoke(
        register({}).click_command,
        [
            str(tone), str(tone.with_name("gap.wav")),
            "-o", str(output),
            "--background", str(background),
            "--no-remove-silence",
        ],
    )

    assert result.exit_code == 0, result.output
    assert 1.7 <= _duration(output) <= 2.3


def test_mixed_audio_formats_are_rejected(tmp_path: Path):
    wav = tmp_path / "a.wav"
    mp3 = tmp_path / "b.mp3"
    _tone(wav, 0.5)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(wav), str(mp3)], check=True
    )
    background = tmp_path / "bg.mp4"
    _background(background)

    result = CliRunner().invoke(
        register({}).click_command,
        [
            str(wav), str(mp3),
            "-o", str(tmp_path / "out.mp4"),
            "--background", str(background),
        ],
    )

    assert result.exit_code != 0
    assert "share one format" in result.output


def test_silent_audio_raises_a_clear_error(tmp_path: Path):
    gap = tmp_path / "silence.wav"
    background = tmp_path / "bg.mp4"
    _silence(gap, 1.0)
    _background(background)

    result = CliRunner().invoke(
        register({}).click_command,
        [
            str(gap),
            "-o", str(tmp_path / "out.mp4"),
            "--background", str(background),
            "--threshold", "-40",
        ],
    )

    assert result.exit_code != 0
    assert "no non-silent segments" in result.output


def test_build_podcast_cleans_its_temp_folder(tmp_path: Path):
    tone = tmp_path / "tone.wav"
    background = tmp_path / "bg.mp4"
    _tone(tone, 0.5)
    _background(background)

    output = tmp_path / "podcast.mp4"
    build_podcast(
        [tone],
        output,
        background,
        threshold=-40.0,
        min_silence_duration=100.0,
    )

    assert output.exists()
    assert not list(tmp_path.glob(".podcast-*"))
