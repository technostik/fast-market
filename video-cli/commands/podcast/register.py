"""Build a video podcast from audio or video files and a looping background.

One command runs the whole chain so a caller (the web UI) follows a single
subprocess: concatenate the clips' audio in order, remove silence from the
merged audio, then loop a silent background video under it. A video input is
used as its audio track: the video stream is ignored.

All inputs in a run are expected to share one format (the concat demuxer
stream-copies them); different runs may use different formats.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import click

from commands.audio_tools import prepare_audio, run_ffmpeg
from commands.base import CommandManifest

DEFAULT_PRESET = "veryfast"
DEFAULT_CRF = 22

_PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow",
)


def compose_background(
    background: str | Path,
    audio_file: str | Path,
    output_file: str | Path,
    *,
    preset: str = DEFAULT_PRESET,
    crf: int = DEFAULT_CRF,
) -> None:
    """Loop the background video under the audio, native resolution, H.264/AAC."""
    run_ffmpeg(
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
        composed_audio = prepare_audio(
            inputs,
            workdir,
            remove_silence=remove_silence,
            threshold=threshold,
            min_silence_duration=min_silence_duration,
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
            raise click.UsageError("podcast requires at least one input file")
        suffixes = {p.suffix.lower() for p in inputs}
        if len(suffixes) > 1:
            raise click.ClickException(
                "All inputs must share one format in a run, got "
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
