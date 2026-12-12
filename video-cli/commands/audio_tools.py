"""Shared audio pipeline for the `podcast` and `extract-audio` commands.

Both commands treat every input as audio: a video file is accepted and only its
audio stream is used. The pipeline is the same in both cases — concatenate the
clips in order, optionally trim silence — and only the final step differs
(a looped background video for `podcast`, an OGG encode for `extract-audio`).

All inputs in a run share one format: the concat demuxer stream-copies them, so
the merge is fast and lossless. Different runs may use different formats.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import click

DETECT_SAMPLE_RATE = 16000

# Containers that typically carry a video track. A "nothing to cut" result is
# never copied byte-for-byte from one of these into the trimmed WAV path: the
# copy would keep a video stream in a file that is about to be encoded as audio.
VIDEO_SUFFIXES = {
    ".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi",
    ".ts", ".mts", ".m2ts", ".flv", ".wmv",
}


def ffmpeg() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def run_ffmpeg(args: list[str], *, label: str, progress: bool = False) -> None:
    """Run ffmpeg, streaming progress key=value lines to stderr when asked."""
    click.echo(f"{label}...", err=True)
    cmd = [ffmpeg(), "-y", "-hide_banner", "-loglevel", "error"]
    if progress:
        cmd += ["-nostats", "-progress", "pipe:2", "-stats_period", "2"]
    cmd += args
    try:
        proc = subprocess.run(cmd)
    except FileNotFoundError as exc:
        raise click.ClickException("ffmpeg is not installed") from exc
    if proc.returncode != 0:
        raise click.ClickException(f"{label} failed (ffmpeg exit {proc.returncode})")


def concat_audio(input_files: list[Path], workdir: Path) -> Path:
    """Concatenate the audio of the inputs with the ffmpeg demuxer, stream copy.

    ``-vn`` drops any video stream, so a multi-clip merge of video recordings
    produces an audio-only intermediate. Every input must share container and
    audio codec; ffmpeg fails loudly otherwise.
    """
    if len(input_files) == 1:
        return input_files[0]
    out = workdir / f"merged{input_files[0].suffix or '.audio'}"
    list_path = workdir / "concat.txt"
    with open(list_path, "w", encoding="utf-8") as fh:
        for path in input_files:
            escaped = str(path.resolve()).replace("'", "'\\''")
            fh.write(f"file '{escaped}'\n")
    run_ffmpeg(
        [
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-vn", "-c", "copy", str(out),
        ],
        label=f"Merging {len(input_files)} audio files",
    )
    return out


def _decode_mono(path: str | Path, sample_rate: int = DETECT_SAMPLE_RATE):
    """Decode an audio stream to mono float samples for RMS silence detection."""
    import numpy as np

    try:
        proc = subprocess.run(
            [
                ffmpeg(), "-v", "error", "-i", str(path), "-vn",
                "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "-",
            ],
            capture_output=True,
        )
    except FileNotFoundError as exc:
        raise click.ClickException("ffmpeg is not installed") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip()
        raise click.ClickException(
            f"Could not decode audio from {path}: {detail or 'no audio stream'}"
        )
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def remove_silence_audio(
    input_file: str | Path,
    output_file: str | Path,
    threshold: float,
    min_silence_duration: float,
) -> tuple[float, float]:
    """Trim silence from an audio file. Returns (original, final) seconds.

    Reuses the video silence detector (``remove_silence.register``) and the
    same keep-plan as ``video remove-silence``. Raises ``SilentVideoError``
    when no non-silent audio is found. Video inputs are accepted: only their
    audio stream is read.
    """
    from commands.remove_silence.register import (
        SilentVideoError,
        detect_silence_segments_simple,
    )
    from commands.remove_silence.transcript import plan_kept_ranges
    from moviepy import AudioFileClip, concatenate_audioclips

    samples = _decode_mono(input_file)
    segments = detect_silence_segments_simple(samples, DETECT_SAMPLE_RATE, threshold)
    if not segments:
        raise SilentVideoError(str(input_file))

    audio = AudioFileClip(str(input_file))
    try:
        duration = float(audio.duration)
        kept = plan_kept_ranges(segments, duration, min_silence_duration)
        if not kept:
            raise SilentVideoError(str(input_file))

        # Nothing long enough to cut: an audio input is kept untouched. A video
        # input is not copied (that would carry its video stream into an
        # audio-only path), so it is written as WAV below instead.
        nothing_to_cut = (
            len(kept) == 1
            and kept[0][0] <= 1e-6
            and kept[0][1] >= duration - 1e-6
        )
        if nothing_to_cut and Path(input_file).suffix.lower() not in VIDEO_SUFFIXES:
            if os.path.abspath(input_file) != os.path.abspath(output_file):
                shutil.copyfile(input_file, output_file)
            return duration, duration

        clips = [audio.subclipped(start, end) for start, end in kept]
        try:
            final = concatenate_audioclips(clips)
            try:
                final.write_audiofile(
                    str(output_file),
                    fps=audio.fps or 44100,
                    codec="pcm_s16le",
                    logger=None,
                )
                final_duration = float(final.duration)
            finally:
                final.close()
        finally:
            for clip in clips:
                clip.close()
        return duration, final_duration
    finally:
        audio.close()


def prepare_audio(
    input_files: list[str | Path],
    workdir: Path,
    *,
    remove_silence: bool,
    threshold: float,
    min_silence_duration: float,
) -> Path:
    """Merge the inputs (audio only) and optionally trim their silences.

    Returns the path of the audio to use for the final render — the merged
    intermediate, or the trimmed WAV. Video inputs are handled like audio.
    """
    inputs = [Path(p).resolve() for p in input_files]
    audio = concat_audio(inputs, workdir)
    if not remove_silence:
        return audio
    trimmed = workdir / "trimmed.wav"
    original, final = remove_silence_audio(
        audio, trimmed, threshold, min_silence_duration
    )
    click.echo(f"Silence removed: {original:.1f}s -> {final:.1f}s", err=True)
    return trimmed
