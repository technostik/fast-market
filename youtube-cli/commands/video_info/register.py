from __future__ import annotations

import json

import click

from commands.base import CommandManifest
from common.cli.helpers import out
from common.core.config import load_youtube_config
from common.youtube.client import QuotaExceededError
from core.engine import build_youtube_client


@click.command(
    "video-info",
    help="Show ownership, privacy and upload status of one or more videos.",
)
@click.argument("video_ids", nargs=-1, required=True)
@click.option(
    "--format",
    "-F",
    "fmt",
    type=click.Choice(["json", "text", "yaml"]),
    default="text",
    show_default=True,
    help="Output format",
)
def video_info_cmd(video_ids: tuple[str, ...], fmt: str):
    """Read video metadata with ``part=snippet,status`` (1 quota unit each).

    Used to verify that an upload landed on the expected channel before the
    source copy is destroyed, and to inspect processing status.
    """
    config = load_youtube_config()
    client = build_youtube_client(config)

    rows: list[dict] = []
    for video_id in video_ids:
        video_id = video_id.strip()
        if not video_id:
            continue
        try:
            status = client.get_video_status(video_id)
        except QuotaExceededError as exc:
            if fmt == "json":
                click.echo(
                    json.dumps(
                        {
                            "ok": False,
                            "error_type": "quota_exceeded",
                            "message": str(exc),
                        },
                        ensure_ascii=False,
                    )
                )
            raise
        if status is None:
            rows.append({"video_id": video_id, "found": False})
        else:
            rows.append({**status, "found": True})

    out(rows, fmt)


def register(plugin_manifests: dict) -> CommandManifest:
    return CommandManifest(name="video-info", click_command=video_info_cmd)
