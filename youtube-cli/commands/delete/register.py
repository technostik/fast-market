from __future__ import annotations

import json

import click

from commands.base import CommandManifest
from common.cli.helpers import out
from common.core.config import load_youtube_config
from common.youtube.client import QuotaExceededError
from core.engine import build_youtube_client


def _emit_quota_error(fmt: str, exc: Exception) -> None:
    """Emit a structured error before the ClickException exits the process."""
    if fmt != "json":
        return
    click.echo(
        json.dumps(
            {"ok": False, "error_type": "quota_exceeded", "message": str(exc)},
            ensure_ascii=False,
        )
    )


@click.command(
    "delete",
    help="Permanently delete videos from the active profile's YouTube channel.",
)
@click.argument("video_ids", nargs=-1, required=True)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip the confirmation prompt (required for non-interactive use).",
)
@click.option(
    "--format",
    "-F",
    "fmt",
    type=click.Choice(["json", "text"]),
    default="text",
    show_default=True,
    help="Output format",
)
def delete_cmd(video_ids: tuple[str, ...], yes: bool, fmt: str):
    """Delete one or more of the channel's own videos (50 quota units each).

    Ownership is checked before anything is deleted: a video that belongs to
    another channel, or no longer exists, is skipped instead of failing the
    whole batch. Deletion is irreversible.
    """
    config = load_youtube_config()
    channel_id = config.get("channel_id") or ""
    client = build_youtube_client(config)

    # Check every ID first so a partial batch never surprises the user: the
    # prompt lists exactly what will be destroyed.
    checked: list[tuple[str, dict | None, str | None]] = []
    for video_id in video_ids:
        video_id = video_id.strip()
        if not video_id:
            continue
        try:
            status = client.get_video_status(video_id)
        except QuotaExceededError as exc:
            _emit_quota_error(fmt, exc)
            raise
        except click.ClickException:
            raise
        except Exception as exc:  # network / API error for this ID only
            checked.append((video_id, None, f"could not read video: {exc}"))
            continue
        if status is None:
            checked.append((video_id, None, "video not found"))
            continue
        owner = status.get("channel_id") or ""
        if channel_id and owner != channel_id:
            checked.append(
                (video_id, status, f"owned by another channel ({owner})")
            )
            continue
        checked.append((video_id, status, None))

    deletable = [(vid, status) for vid, status, err in checked if err is None]
    if deletable and not yes:
        click.confirm(
            f"Permanently delete {len(deletable)} video(s) from YouTube channel "
            f"{channel_id or 'active channel'}? This cannot be undone.",
            abort=True,
        )

    deleted: list[dict] = []
    failed: list[dict] = []
    skipped: list[dict] = []
    for video_id, status, error in checked:
        if error is not None:
            skipped.append({"video_id": video_id, "reason": error})
            continue
        try:
            client.delete_video(video_id)
        except QuotaExceededError as exc:
            # Quota is global: stop instead of burning calls.
            _emit_quota_error(fmt, exc)
            raise
        except click.ClickException:
            # Auth problems are global too: stop instead of burning calls.
            raise
        except Exception as exc:
            failed.append({"video_id": video_id, "error": str(exc)})
            continue
        deleted.append(
            {"video_id": video_id, "title": (status or {}).get("title", "")}
        )

    out(
        {
            "channel_id": channel_id,
            "deleted": deleted,
            "failed": failed,
            "skipped": skipped,
        },
        fmt,
    )
    if failed or skipped:
        raise SystemExit(1)


def register(plugin_manifests: dict) -> CommandManifest:
    return CommandManifest(name="delete", click_command=delete_cmd)
