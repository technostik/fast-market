"""Build a video podcast from audio files and a looping background video.

One command runs the whole chain so a caller (the web UI) follows a single
subprocess: concatenate the audio clips in order, remove silence from the
merged audio, then loop a silent background video under it.

All audio inputs in a run are expected to share one format (the concat
demuxer stream-copies them); different runs may use different formats.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import click

from commands.base import CommandManifest

DEFAULT_PRESET = "veryfast"
DEFAULT_CRF = 22
DETECT_SAMPLE_RATE = 16000

_PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow",
)


def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _run(args: list[str], *, label: str, progress: bool = False) -> None:
    """Run ffmpeg, streaming progress key=value lines to stderr when asked."""
    click.echo(f"{label}...", err=True)
    cmd = [_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error"]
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
    """Concatenate audio with the ffmpeg demuxer, stream copy (same format)."""
    if len(input_files) == 1:
        return input_files[0]
    out = workdir / f"merged{input_files[0].suffix or '.audio'}"
    list_path = workdir / "concat.txt"
    with open(list_path, "w", encoding="utf-8") as fh:
        for path in input_files:
            escaped = str(path.resolve()).replace("'", "'\\''")
            fh.write(f"file '{escaped}'\n")
    _run(
        ["-f", "concat", "-safe", "0", "-i", str(list_path), "-c", "copy", str(out)],
        label=f"Merging {len(input_files)} audio files",
    )
    return out


def _decode_mono(path: str | Path, sample_rate: int = DETECT_SAMPLE_RATE):
    """Decode an audio stream to mono float samples for RMS silence detection."""
    import numpy as np

    try:
        proc = subprocess.run(
            [
                _ffmpeg(), "-v", "error", "-i", str(path), "-vn",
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
    when no non-silent audio is found.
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

        # Nothing long enough to cut: keep the audio untouched.
        if len(kept) == 1 and kept[0][0] <= 1e-6 and kept[0][1] >= duration - 1e-6:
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


def compose_background(
    background: str | Path,
    audio_file: str | Path,
    output_file: str | Path,
    *,
    preset: str = DEFAULT_PRESET,
    crf: int = DEFAULT_CRF,
) -> None:
    """Loop the background video under the audio, native resolution, H.264/AAC."""
    _run(
        [
            "-stream_loop", "-1", "-i", str(background),
            "-i", str(audio_file),
            "-map", "0:v:0", "-map", "1:a:0",
            "-shortest",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1",
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            str(output_file),
        ],
        label="Rendering background video",
        progress=True,
    )


def build_podcast(
    input_files: list[str | Path],
    output_file: str | Path,
    background: str | Path,
    *,
    threshold: float,
    min_silence_duration: float,
    remove_silence: bool = True,
    preset: str = DEFAULT_PRESET,
    crf: int = DEFAULT_CRF,
) -> str:
    """Merge audio -> remove silence -> loop background. Returns the output path."""
    inputs = [Path(p).resolve() for p in input_files]
    out = Path(output_file).resolve()

    workdir = Path(tempfile.mkdtemp(prefix=".podcast-", dir=str(out.parent)))
    try:
        audio = concat_audio(inputs, workdir)
        composed_audio = audio
        if remove_silence:
            trimmed = workdir / "trimmed.wav"
            original, final = remove_silence_audio(
                audio, trimmed, threshold, min_silence_duration
            )
            composed_audio = trimmed
            click.echo(
                f"Silence removed: {original:.1f}s -> {final:.1f}s", err=True
            )
        compose_background(
            background, composed_audio, out, preset=preset, crf=crf
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return str(out)


def register(plugin_manifests: dict) -> CommandManifest:
    @click.command("podcast")
    @click.argument("input_files", nargs=-1, type=click.Path(exists=True), required=True)
    @click.option("--output", "-o", type=click.Path(), required=True, help="Output MP4 path")
    @click.option("--background", "-b", type=click.Path(exists=True), required=True,
                  help="Silent background video, looped under the audio")
    @click.option("--no-remove-silence", is_flag=True, default=False,
                  help="Skip silence removal")
    @click.option("--threshold", "-t", type=float, default=None,
                  help="Silence threshold in dB (default: video config / -55)")
    @click.option("--min-silence-duration", type=float, default=None,
                  help="Max silence kept between speech, in ms (default: video config / 150)")
    @click.option("--preset", type=click.Choice(_PRESETS), default=DEFAULT_PRESET,
                  show_default=True, help="x264 preset for the background render")
    @click.option("--crf", type=click.IntRange(0, 51), default=DEFAULT_CRF,
                  show_default=True, help="x264 quality (lower = better)")
    def podcast_cmd(
        input_files: tuple[str, ...],
        output: str,
        background: str,
        no_remove_silence: bool,
        threshold: float | None,
        min_silence_duration: float | None,
        preset: str,
        crf: int,
    ):
        """Build a podcast video: merge audio, remove silence, loop a background."""
        inputs = [Path(f) for f in input_files]
        if not inputs:
            raise click.UsageError("podcast requires at least one audio file")
        suffixes = {p.suffix.lower() for p in inputs}
        if len(suffixes) > 1:
            raise click.ClickException(
                "All audio inputs must share one format in a run, got "
                + ", ".join(sorted(suffixes))
            )

        threshold_value = threshold
        min_silence_value = min_silence_duration
        if not no_remove_silence and (
            threshold_value is None or min_silence_value is None
        ):
            from commands.remove_silence.config import resolve_rhythm_params

            params = resolve_rhythm_params(
                {
                    "threshold": threshold_value,
                    "min_silence_duration": min_silence_value,
                }
            )
            threshold_value = params["threshold"]
            min_silence_value = params["min_silence_duration"]

        try:
            build_podcast(
                inputs,
                output,
                background,
                threshold=threshold_value if threshold_value is not None else -55.0,
                min_silence_duration=(
                    min_silence_value if min_silence_value is not None else 150.0
                ),
                remove_silence=not no_remove_silence,
                preset=preset,
                crf=crf,
            )
        except RuntimeError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(str(Path(output).resolve()))

    return CommandManifest(name="podcast", click_command=podcast_cmd)
