"""Tests for `video concat --copy` (ffmpeg concat demuxer, no re-encode)."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent.parent))

from commands.concat.register import concat_streams_copy, register  # noqa: E402


def test_concat_streams_copy_writes_ordered_list_and_uses_copy(tmp_path: Path):
    first = tmp_path / "first clip.mp4"
    second = tmp_path / "bob's clip.mp4"
    first.write_bytes(b"x")
    second.write_bytes(b"x")
    output = tmp_path / "merged.mp4"

    captured: dict = {}

    def fake_run(cmd, check):
        captured["cmd"] = cmd
        list_path = Path(cmd[cmd.index("-i") + 1])
        captured["list_path"] = list_path
        captured["list"] = list_path.read_text(encoding="utf-8")
        assert check is True
        Path(cmd[-1]).write_bytes(b"merged")

    with patch("commands.concat.register.subprocess.run", side_effect=fake_run):
        result = concat_streams_copy([str(first), str(second)], str(output))

    assert result == str(output)
    lines = captured["list"].splitlines()
    assert lines[0] == f"file '{first.resolve()}'"
    assert lines[1].startswith("file '")
    # A single quote in the path is escaped by closing and reopening the quote.
    assert "bob'\\''s clip.mp4" in lines[1]
    cmd = captured["cmd"]
    assert cmd[:3] == ["ffmpeg", "-y", "-hide_banner"]
    assert ["-f", "concat", "-safe", "0"] == cmd[cmd.index("-f"):cmd.index("-f") + 4]
    assert "-c" in cmd and cmd[cmd.index("-c") + 1] == "copy"
    assert not captured["list_path"].exists(), "temp concat list must be removed"


def test_copy_with_modal_is_rejected(tmp_path: Path):
    clip = tmp_path / "a.mp4"
    clip.write_bytes(b"x")
    runner = CliRunner()
    result = runner.invoke(
        register({}).click_command,
        [str(clip), str(clip), "-o", str(tmp_path / "out.mp4"), "--copy", "--modal"],
    )
    assert result.exit_code != 0
    assert "cannot be combined" in result.output


def test_cli_copy_dispatches_to_stream_copy(tmp_path: Path):
    first = tmp_path / "a.mp4"
    second = tmp_path / "b.mp4"
    first.write_bytes(b"x")
    second.write_bytes(b"x")
    output = tmp_path / "out.mp4"

    with patch(
        "commands.concat.register.concat_streams_copy", return_value=str(output)
    ) as stream_copy:
        result = CliRunner().invoke(
            register({}).click_command,
            [str(first), str(second), "-o", str(output), "--copy"],
        )

    assert result.exit_code == 0, result.output
    stream_copy.assert_called_once()
    args, _ = stream_copy.call_args
    assert args[0] == [str(first.resolve()), str(second.resolve())]
    assert args[1] == str(output)
    assert str(output) in result.output


def test_cli_requires_two_inputs(tmp_path: Path):
    clip = tmp_path / "a.mp4"
    clip.write_bytes(b"x")
    result = CliRunner().invoke(
        register({}).click_command, [str(clip), "-o", str(tmp_path / "out.mp4")]
    )
    assert result.exit_code != 0
    assert "at least 2" in result.output
