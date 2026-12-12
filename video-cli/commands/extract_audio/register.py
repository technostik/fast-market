"""Extract the audio track of media files to OGG, optionally after trimming silence.

A video input is treated as an audio recording: only its audio stream is read
and the video track is ignored. The pipeline is the same as `video podcast`
(merge the clips in order, optionally remove silence); it just stops before the
background render and encodes an OGG/Vorbis file instead.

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

DEFAULT_SUFFIX = ".ogg"
DEFAULT_VORBIS_QUALITY = 5


def encode_ogg(source: str | Path, output: str | Path) -> None:
    """Encode the audio of `source` to OGG/Vorbis, dropping any video stream."""
    run_ffmpeg(
        [
            "-i", str(source), "-vn",
            "-c:a", "libvorbis", "-q:a", str(DEFAULT_VORBIS_QUALITY),
            str(output),
        ],
        label="Encoding OGG audio",
    )


def extract_audio(
    input_files: list[str | Path],
    output_file: str | Path,
    *,
    threshold: float,
    min_silence_duration: float,
    remove_silence: bool = True,
) -> str:
    """Merge inputs -> optional silence removal -> OGG encode.

    Returns the output path. Video inputs contribute their audio stream only.
    """
    inputs = [Path(p).resolve() for p in input_files]
    out = Path(output_file).resolve()

    workdir = Path(tempfile.mkdtemp(prefix=".extract-audio-", dir=str(out.parent)))
    try:
        audio = prepare_audio(
            inputs,
            workdir,
            remove_silence=remove_silence,
            threshold=threshold,
            min_silence_duration=min_silence_duration,
        )
        encode_ogg(audio, out)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return str(out)


def register(plugin_manifests: dict) -> CommandManifest:
    @click.command("extract-audio")
    @click.argument("input_files", nargs=-1, type=click.Path(exists=True), required=True)
    @click.option(
        "--output", "-o", type=click.Path(), default=None,
        help=f"Output OGG path (default: <first input stem>_audio{DEFAULT_SUFFIX})",
    )
    @click.option("--no-remove-silence", is_flag=True, default=False,
                  help="Extract the audio without trimming pauses")
    @click.option("--threshold", "-t", type=float, default=None,
                  help="Silence threshold in dB (default: video config / -55)")
    @click.option("--min-silence-duration", type=float, default=None,
                  help="Max silence kept between speech, in ms (default: video config / 150)")
    def extract_audio_cmd(
        input_files: tuple[str, ...],
        output: str | None,
        no_remove_silence: bool,
        threshold: float | None,
        min_silence_duration: float | None,
    ):
        """Extract the audio track to OGG (video inputs: the video track is ignored)."""
        inputs = [Path(f) for f in input_files]
        if not inputs:
            raise click.UsageError("extract-audio requires at least one input file")
        suffixes = {p.suffix.lower() for p in inputs}
        if len(suffixes) > 1:
            raise click.ClickException(
                "All inputs must share one format in a run, got "
                + ", ".join(sorted(suffixes))
            )

        output_path = (
            Path(output)
            if output
            else inputs[0].parent / f"{inputs[0].stem}_audio{DEFAULT_SUFFIX}"
        )
        if output_path.suffix.lower() != DEFAULT_SUFFIX:
            raise click.ClickException(
                f"Output must be an {DEFAULT_SUFFIX} file, got {output_path.suffix!r}"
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
            extract_audio(
                inputs,
                output_path,
                threshold=threshold_value if threshold_value is not None else -55.0,
                min_silence_duration=(
                    min_silence_value if min_silence_value is not None else 150.0
                ),
                remove_silence=not no_remove_silence,
            )
        except RuntimeError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(str(Path(output_path).resolve()))

    return CommandManifest(name="extract-audio", click_command=extract_audio_cmd)
