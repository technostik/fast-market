from __future__ import annotations

from pathlib import Path

import click

from commands.base import CommandManifest
from commands.remove_silence.config import DEFAULT_THRESHOLD, resolve_rhythm_params
from commands.remove_silence.transcript import DEFAULT_MIN_SILENCE_DURATION


# YouTube Shorts hard limit. The pipeline stops before transcription when the
# silenced clip is longer than this — it is not a Short.
SHORTS_MAX_SECONDS = 180.0


def _format_duration(seconds: float | None) -> str:
    """Format seconds as '125s ≈ 2:05'. Missing values stay readable."""
    if seconds is None:
        return "?"
    mins = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{seconds:.0f}s ≈ {mins}:{secs:02d}"


def shorts_limit_error(seconds: float | None, *, limit: float = SHORTS_MAX_SECONDS) -> str | None:
    """Return the stop message when the silenced clip is over the Shorts limit.

    ``None`` and a length at or under the limit are allowed. Strictly over stops
    the pipeline before transcription or subtitle burn.
    """
    if seconds is None or seconds <= limit:
        return None
    return (
        f"Pipeline stopped: video length {_format_duration(seconds)} exceeds "
        f"{limit:.0f}s Shorts limit. Not a Short."
    )


def register(plugin_manifests: dict) -> CommandManifest:
    @click.command("pipeline")
    @click.argument("input_file", type=click.Path(exists=True))
    @click.option("--output", "-o", type=click.Path(), default=None, help="Final subtitled output path")
    @click.option("--workdir", type=click.Path(file_okay=False), default=None, help="Directory for intermediate files")
    @click.option("--threshold", "-t", type=float, default=None,
                  help="Silence threshold in dB "
                       f"(default: {DEFAULT_THRESHOLD:g}, or remove_silence.threshold in config)")
    @click.option("--language", "-l", default="fr", show_default=True, help="Language code or 'auto'")
    @click.option("--model", "-m", default="medium", show_default=True, help="Whisper model size")
    @click.option("--font-size", default=96, show_default=True, help="Subtitle font size")
    @click.option("--min-silence-duration", type=float, default=None,
                  help="Silences longer than this (ms) are cut down to exactly this value, "
                       "split evenly on both sides; shorter/equal silences kept whole "
                       f"(default: {DEFAULT_MIN_SILENCE_DURATION:.0f}ms, or remove_silence.min_silence_duration in config)")
    @click.option("--modal/--local", default=False, show_default=True, help="Run all media steps on Modal instead of locally")
    def pipeline_cmd(
        input_file: str,
        output: str | None,
        workdir: str | None,
        threshold: float,
        language: str,
        model: str,
        font_size: int,
        min_silence_duration: float | None,
        modal: bool,
    ):
        """Run remove-silence -> extract-transcript -> burn-subtitles. Stops if result > 3 min (Shorts limit)."""
        input_path = Path(input_file).resolve()
        d = Path(workdir).resolve() if workdir else input_path.parent
        d.mkdir(parents=True, exist_ok=True)
        no_silence = d / f"{input_path.stem}_nosilence.mp4"
        ass_path = d / f"{input_path.stem}.ass"
        output_path = Path(output).resolve() if output else d / f"{input_path.stem}_subtitled.mp4"

        # Resolve threshold and min_silence_duration from CLI > config > defaults
        rhythm = resolve_rhythm_params({
            "threshold": threshold,
            "min_silence_duration": min_silence_duration,
        })
        threshold = rhythm["threshold"]
        min_silence = rhythm["min_silence_duration"]

        if modal:
            try:
                from modal_client.app import app
                from modal_client.remote_steps import run_media_pipeline
            except ImportError as exc:
                raise click.ClickException(f"modal not installed: {exc}") from exc
            click.echo("Running full video pipeline on Modal...", err=True)
            with app.run():
                result = run_media_pipeline.remote(
                    input_path.read_bytes(), input_path.name, True, threshold, min_silence,
                    True, None, True, language, model, font_size, False,
                )
            orig_dur = result.get("original_duration")
            final_dur = result.get("final_duration")
            click.echo(
                f"⏱ Video length: {_format_duration(final_dur)} "
                f"(was {_format_duration(orig_dur)} before silence removal)",
                err=True,
            )
            limit_error = result.get("error") or shorts_limit_error(final_dur)
            if result.get("stopped") or limit_error:
                raise click.ClickException(
                    limit_error or "Pipeline stopped: video is over the 3-minute Shorts limit. Not a Short."
                )
            output_path.write_bytes(result["video_bytes"])
            if result.get("ass_bytes"):
                ass_path.write_bytes(result["ass_bytes"])
        else:
            from commands.remove_silence.register import remove_silence_simple
            from commands.extract_transcript.register import generate_karaoke_ass
            from commands.burn_subtitles.register import burn_ass_subtitles
            click.echo("Removing silence...", err=True)
            _, orig_dur, final_dur = remove_silence_simple(str(input_path), str(no_silence), threshold, min_silence_duration=min_silence, progress_cb=None)
            click.echo(
                f"⏱ Video length: {_format_duration(final_dur)} "
                f"(was {_format_duration(orig_dur)} before silence removal)",
                err=True,
            )
            limit_error = shorts_limit_error(final_dur)
            if limit_error:
                raise click.ClickException(limit_error)
            click.echo("Extracting transcript...", err=True)
            generate_karaoke_ass(str(no_silence), str(ass_path), language, model, font_size, progress_cb=None)
            click.echo("Burning subtitles...", err=True)
            burn_ass_subtitles(str(no_silence), str(ass_path), str(output_path), font_size, progress_cb=None)

        # Last status line is the clip length, not how long the command ran.
        click.echo(f"⏱ Video length: {_format_duration(final_dur)}", err=True)
        click.echo(str(output_path))

    return CommandManifest(name="pipeline", click_command=pipeline_cmd)
