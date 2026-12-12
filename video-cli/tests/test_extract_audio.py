"""Tests for `video extract-audio` (merge -> silence removal -> OGG encode).

The integration cases generate tiny media with ffmpeg; no Whisper or Modal.
A video input must behave exactly like its audio track: the video stream is
never present in the output.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent.parent))

from commands.extract_audio.register import extract_audio, register  # noqa: E402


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


def _video(path: Path, seconds: float = 2.0) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=blue:s=160x90:r=10:d={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(path),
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


def _streams(path: Path) -> list[tuple[str, str]]:
    result = subprocess.run(
        [
            "ffprobe", "-v", "quiet", "-show_entries", "stream=codec_type,codec_name",
            "-of", "csv=p=0", str(path),
        ],
        capture_output=True, text=True, check=True,
    )
    return [tuple(line.split(",")) for line in result.stdout.split() if line]


def test_video_input_becomes_audio_only_ogg(tmp_path: Path):
    video = tmp_path / "obs.mp4"
    _video(video, 2.0)
    output = tmp_path / "obs_audio.ogg"

    result = CliRunner().invoke(
        register({}).click_command,
        [str(video), "-o", str(output), "--threshold", "-40"],
    )

    assert result.exit_code == 0, result.output
    assert output.exists()
    assert _streams(output) == [("vorbis", "audio")]
    assert 1.7 <= _duration(output) <= 2.3


def test_merges_clips_and_removes_silence(tmp_path: Path):
    tone1 = tmp_path / "tone1.wav"
    gap = tmp_path / "gap.wav"
    tone2 = tmp_path / "tone2.wav"
    _tone(tone1, 1.0)
    _silence(gap, 1.5)
    _tone(tone2, 1.0, frequency=660)
    output = tmp_path / "merged.ogg"

    result = CliRunner().invoke(
        register({}).click_command,
        [
            str(tone1), str(gap), str(tone2),
            "-o", str(output),
            "--threshold", "-40",
            "--min-silence-duration", "100",
        ],
    )

    assert result.exit_code == 0, result.output
    assert output.exists()
    # 3.5 s of input with ~1.4 s of silence cut, plus the kept 100 ms.
    assert 1.8 <= _duration(output) <= 3.0
    assert "Silence removed:" in result.output


def test_no_remove_silence_keeps_the_full_length(tmp_path: Path):
    tone = tmp_path / "tone.wav"
    gap = tmp_path / "gap.wav"
    _tone(tone, 1.0)
    _silence(gap, 1.0)

    result = CliRunner().invoke(
        register({}).click_command,
        [str(tone), str(gap), "-o", str(tmp_path / "full.ogg"), "--no-remove-silence"],
    )

    assert result.exit_code == 0, result.output
    assert 1.7 <= _duration(tmp_path / "full.ogg") <= 2.3


def test_default_output_is_first_stem_audio_ogg(tmp_path: Path):
    video = tmp_path / "session.mp4"
    _video(video, 1.0)

    result = CliRunner().invoke(register({}).click_command, [str(video)])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "session_audio.ogg").exists()
    assert result.output.strip().endswith("session_audio.ogg")


def test_mixed_formats_are_rejected(tmp_path: Path):
    wav = tmp_path / "a.wav"
    mp3 = tmp_path / "b.mp3"
    _tone(wav, 0.5)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(wav), str(mp3)], check=True
    )

    result = CliRunner().invoke(
        register({}).click_command,
        [str(wav), str(mp3), "-o", str(tmp_path / "out.ogg")],
    )

    assert result.exit_code != 0
    assert "share one format" in result.output


def test_non_ogg_output_is_rejected(tmp_path: Path):
    tone = tmp_path / "tone.wav"
    _tone(tone, 0.5)

    result = CliRunner().invoke(
        register({}).click_command,
        [str(tone), "-o", str(tmp_path / "out.mp3")],
    )

    assert result.exit_code != 0
    assert ".ogg" in result.output


def test_silent_audio_raises_a_clear_error(tmp_path: Path):
    gap = tmp_path / "silence.wav"
    _silence(gap, 1.0)

    result = CliRunner().invoke(
        register({}).click_command,
        [str(gap), "-o", str(tmp_path / "out.ogg"), "--threshold", "-40"],
    )

    assert result.exit_code != 0
    assert "no non-silent segments" in result.output


def test_extract_audio_cleans_its_temp_folder(tmp_path: Path):
    tone = tmp_path / "tone.wav"
    _tone(tone, 0.5)
    output = tmp_path / "out.ogg"

    extract_audio(
        [tone],
        output,
        threshold=-40.0,
        min_silence_duration=100.0,
    )

    assert output.exists()
    assert not list(tmp_path.glob(".extract-audio-*"))
