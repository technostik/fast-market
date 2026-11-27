"""The combined pipeline must stop when the silenced clip is over 3 minutes."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from commands.pipeline.register import SHORTS_MAX_SECONDS, shorts_limit_error


def test_under_limit_is_allowed():
    assert shorts_limit_error(179.9) is None
    assert shorts_limit_error(SHORTS_MAX_SECONDS) is None
    assert shorts_limit_error(None) is None


def test_over_limit_stops_with_video_length():
    message = shorts_limit_error(181.0)
    assert message is not None
    assert "3:01" in message
    assert "Not a Short" in message
    assert "181" in message or "3:01" in message


def test_modal_pipeline_stops_before_transcription(monkeypatch):
    """A silenced clip over 3:00 must not be transcribed or subtitled."""
    from modal_client import remote_steps

    def fake_remove(current_path, out_path, threshold, min_silence_duration):
        Path(out_path).write_bytes(b"silenced")
        return out_path, 240.0, 200.0

    def fail_transcribe(*_args, **_kwargs):
        raise AssertionError("transcription must not run when the clip is over 3:00")

    monkeypatch.setattr(remote_steps, "_remove_silence", fake_remove)
    monkeypatch.setattr(remote_steps, "_transcribe_to_ass", fail_transcribe)
    monkeypatch.setattr(remote_steps, "_burn_subtitles", fail_transcribe)

    result = remote_steps._run_media_pipeline_impl(
        b"input-bytes",
        "clip.mp4",
        do_remove_silence=True,
        do_transcribe=True,
        do_burn_subtitles=True,
    )

    assert result["stopped"] is True
    assert result["final_duration"] == 200.0
    assert "Not a Short" in result["error"]
    assert result["ass_bytes"] == b""
