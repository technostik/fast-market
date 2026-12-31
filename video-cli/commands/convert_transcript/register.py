from __future__ import annotations

import json
from pathlib import Path

import click

from commands.base import CommandManifest
from commands.extract_transcript.register import (
    _write_ass_segments,
    _write_json,
    _write_srt_segments,
    _write_txt_segments,
)

_FORMATS = ("ass", "srt", "txt", "json")


def _selected_formats(formats: tuple[str, ...], output: str | None) -> list[str]:
    selected: list[str] = []
    for raw in formats:
        for part in str(raw).split(","):
            fmt = part.strip().lower()
            if not fmt:
                continue
            if fmt not in _FORMATS:
                raise click.ClickException(f"Unsupported format {fmt!r} (use: {', '.join(_FORMATS)})")
            if fmt not in selected:
                selected.append(fmt)
    if not selected:
        if output:
            ext = Path(output).suffix.lower().lstrip(".")
            if ext in _FORMATS:
                selected = [ext]
        if not selected:
            selected = ["ass"]
    return selected


def _target_paths(input_path: Path, output: str | None, formats: list[str]) -> dict[str, Path]:
    if output and len(formats) == 1:
        return {formats[0]: Path(output)}
    base = Path(output) if output else input_path.with_suffix("")
    if output:
        base = base.with_suffix("")
    return {fmt: Path(f"{base}.{fmt}") for fmt in formats}


def register(plugin_manifests: dict) -> CommandManifest:
    @click.command("convert-transcript")
    @click.argument("input_json", type=click.Path(exists=True))
    @click.option(
        "--output", "-o", type=click.Path(), default=None,
        help="Output file path (or base path when several formats are requested).",
    )
    @click.option(
        "--format", "-f", "formats", multiple=True,
        help="Output format(s): ass, srt, txt or json. Repeat or comma-separate. "
             "Default: inferred from -o, else ass.",
    )
    @click.option("--language", "-l", default=None, help="Override language code (default: from input JSON).")
    @click.option("--font-size", default=96, show_default=True, help="Font size (ASS only)")
    def convert_transcript_cmd(
        input_json: str,
        output: str | None,
        formats: tuple[str, ...],
        language: str | None,
        font_size: int,
    ):
        """Convert word-timestamped transcript JSON (e.g. TinyASR output) to ASS/SRT/TXT/JSON.

        The input may be TinyASR native JSON (segments with words, or a flat
        word list) or an already-canonical fast-market transcript.
        """
        from common.stt.tinyasr import TinyASRError, convert_raw_tinyasr

        input_path = Path(input_json).resolve()
        try:
            raw = json.loads(input_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise click.ClickException(f"Cannot read JSON {input_path}: {exc}") from exc
        try:
            canonical = convert_raw_tinyasr(raw, language=language)
        except TinyASRError as exc:
            raise click.ClickException(str(exc)) from exc

        segments = canonical.get("segments", [])
        if not segments:
            raise click.ClickException("Transcript contains no segments/words to convert.")

        selected = _selected_formats(formats, output)
        targets = _target_paths(input_path, output, selected)
        lang = canonical.get("language") or language or "auto"
        for fmt, path in targets.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            if fmt == "ass":
                _write_ass_segments(str(path), segments, font_size, 35)
            elif fmt == "srt":
                _write_srt_segments(str(path), segments)
            elif fmt == "txt":
                _write_txt_segments(str(path), segments)
            elif fmt == "json":
                _write_json(str(path), segments, lang)
            click.echo(str(path))

    return CommandManifest(name="convert-transcript", click_command=convert_transcript_cmd)
