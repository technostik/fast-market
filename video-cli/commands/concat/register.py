from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import click

from commands.base import CommandManifest


def concat_streams_copy(input_files: list[str], output_file: str) -> str:
    """Concatenate media with the ffmpeg concat demuxer, without re-encoding.

    Every input must share codec and stream parameters (same encoding,
    resolution and container); ffmpeg fails loudly otherwise. Works for
    video-only, audio-only, and muxed files alike.
    """
    fd, list_path = tempfile.mkstemp(prefix="concat-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for path in input_files:
                # ffmpeg concat files use single quotes around paths; a quote
                # inside the path is escaped by closing/reopening the quote.
                escaped = str(Path(path).resolve()).replace("'", "'\\''")
                fh.write(f"file '{escaped}'\n")

        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", list_path,
                "-c", "copy", output_file,
            ],
            check=True,
        )
    finally:
        try:
            os.unlink(list_path)
        except FileNotFoundError:
            pass

    return output_file


def concat_videos_simple(input_files: list[str], output_file: str) -> str:
    """Concatenate 2+ videos into one (hard cut, no transition).

    Always re-encodes to libx264/aac so mismatched source codecs or
    resolutions are handled by construction, matching this repo's
    convention (no separate codec-compatibility pre-check).
    """
    from moviepy import concatenate_videoclips

    from commands.media_open import open_video_clip

    clips = [open_video_clip(f) for f in input_files]
    same_size = len({tuple(c.size) for c in clips}) == 1
    method = "chain" if same_size else "compose"
    final = concatenate_videoclips(clips, method=method)

    temp_audio = os.path.join(os.path.dirname(os.path.abspath(output_file)), "temp-audio-concat.m4a")
    final.write_videofile(
        output_file,
        codec="libx264",
        audio_codec="aac",
        temp_audiofile=temp_audio,
        remove_temp=True,
        audio_bitrate="192k",
        preset="medium",
    )

    final.close()
    for c in clips:
        c.close()

    return output_file


def register(plugin_manifests: dict) -> CommandManifest:
    @click.command("concat")
    @click.argument("input_files", nargs=-1, type=click.Path(exists=True), required=True)
    @click.option("--output", "-o", type=click.Path(), required=True, help="Output file path")
    @click.option("--copy/--reencode", "copy_streams", default=False, show_default=True,
                  help="Stream-copy with the ffmpeg concat demuxer (inputs must share codec/container).")
    @click.option("--modal/--local", default=False, show_default=True, help="Run this step on Modal instead of locally.")
    def concat_cmd(input_files: tuple[str, ...], output: str, copy_streams: bool, modal: bool):
        """Concatenate 2+ media files into one (hard cut, no transition)."""
        if len(input_files) < 2:
            raise click.UsageError("concat requires at least 2 input files")
        if copy_streams and modal:
            raise click.UsageError("--copy is local-only and cannot be combined with --modal")
        output_path = Path(output).resolve()
        input_paths = [Path(f).resolve() for f in input_files]

        mode = "stream copy" if copy_streams else "re-encode"
        click.echo(f"Concatenating {len(input_paths)} files ({mode})...", err=True)
        if modal:
            from commands.remote import run_remote_concat_videos
            run_remote_concat_videos(input_paths, output_path)
        elif copy_streams:
            concat_streams_copy([str(p) for p in input_paths], str(output_path))
        else:
            concat_videos_simple([str(p) for p in input_paths], str(output_path))
        click.echo(str(output_path))

    return CommandManifest(name="concat", click_command=concat_cmd)
