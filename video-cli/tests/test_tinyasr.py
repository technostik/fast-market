from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from common.stt.tinyasr import convert_raw_tinyasr  # noqa: E402


RAW = {
    "language": "fr",
    "segments": [
        {
            "start": 0.0,
            "end": 1.2,
            "text": "Bonjour tout le monde.",
            "words": [
                {"text": "Bonjour", "start": 0.0, "end": 0.4, "join": False},
                {"text": "tout", "start": 0.4, "end": 0.6, "join": False},
                {"text": "le", "start": 0.6, "end": 0.7, "join": False},
                {"text": "monde.", "start": 0.7, "end": 1.2, "join": False},
            ],
        }
    ],
}


def test_convert_preserves_segment_and_word_timings():
    out = convert_raw_tinyasr(RAW)
    assert out["language"] == "fr"
    assert out["text"] == "Bonjour tout le monde."
    assert out["words"][0] == {"word": "Bonjour", "start": 0.0, "end": 0.4}
    assert out["segments"][0]["words"][3]["word"] == "monde."
    assert out["segments"][0]["start"] == 0.0
    assert out["segments"][0]["end"] == 1.2


def test_convert_flat_words_groups_into_segments():
    out = convert_raw_tinyasr(
        {
            "language": "en",
            "words": [
                {"text": "Hello", "start": 0.0, "end": 0.3},
                {"text": "world.", "start": 0.3, "end": 0.6},
                {"text": "Next", "start": 2.0, "end": 2.3},
                {"text": "one.", "start": 2.3, "end": 2.6},
            ],
        }
    )
    assert len(out["segments"]) == 2
    assert out["segments"][0]["text"] == "Hello world."
    assert out["segments"][1]["text"] == "Next one."
    assert len(out["words"]) == 4


def test_convert_joins_word_without_space():
    out = convert_raw_tinyasr(
        {
            "language": "fr",
            "segments": [
                {
                    "start": 0.0,
                    "end": 1.0,
                    "words": [
                        {"text": "l'", "start": 0.0, "end": 0.2, "join": False},
                        {"text": "école", "start": 0.2, "end": 1.0, "join": True},
                    ],
                }
            ],
        }
    )
    assert out["segments"][0]["text"] == "l'école"
    assert out["text"] == "l'école"


def test_convert_clamps_zero_duration_and_drops_empty():
    out = convert_raw_tinyasr(
        {
            "language": "fr",
            "segments": [
                {
                    "start": 1.0,
                    "end": 1.0,
                    "text": "Ok",
                    "words": [{"text": "Ok", "start": 1.0, "end": 1.0}],
                },
                {"start": 2.0, "end": 3.0, "text": "  "},
            ],
        }
    )
    assert len(out["segments"]) == 1
    assert out["segments"][0]["words"][0]["end"] > out["segments"][0]["words"][0]["start"]


def test_convert_cli_writes_ass_srt_txt_json(tmp_path):
    from commands.convert_transcript.register import register

    src = tmp_path / "raw.json"
    src.write_text(json.dumps(RAW), encoding="utf-8")
    base = tmp_path / "out"
    result = CliRunner().invoke(
        register({}).click_command,
        [str(src), "-o", str(base), "-f", "ass,srt,txt,json", "--font-size", "64"],
    )
    assert result.exit_code == 0, result.output
    ass = (tmp_path / "out.ass").read_text(encoding="utf-8")
    assert "[Events]" in ass and "Bonjour" in ass and "Fontsize" in ass and ",64," in ass
    srt = (tmp_path / "out.srt").read_text(encoding="utf-8")
    assert "00:00:00,000 --> 00:00:01,199" in srt
    txt = (tmp_path / "out.txt").read_text(encoding="utf-8")
    assert txt.strip() == "Bonjour tout le monde."
    payload = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert payload["text"] == "Bonjour tout le monde."
    assert payload["words"][0]["word"] == "Bonjour"


def test_extract_transcript_engine_tinyasr_dispatch(tmp_path):
    import commands.extract_transcript.register as etr

    video = tmp_path / "talk.mp4"
    video.write_bytes(b"fake")
    segments = [{"start": 0.0, "end": 1.0, "text": "Salut", "words": [{"word": "Salut", "start": 0.0, "end": 1.0}]}]
    with patch.object(etr, "_transcribe_tinyasr_segments", return_value=segments) as tiny:
        result = CliRunner().invoke(
            etr.register({}).click_command,
            [str(video), "-f", "ass", "-o", str(tmp_path / "talk.ass"), "--engine", "tinyasr"],
        )
    assert result.exit_code == 0, result.output
    tiny.assert_called_once()
    assert (tmp_path / "talk.ass").exists()


def test_extract_transcript_use_groq_conflicts_with_engine(tmp_path):
    import commands.extract_transcript.register as etr

    video = tmp_path / "talk.mp4"
    video.write_bytes(b"fake")
    result = CliRunner().invoke(
        etr.register({}).click_command,
        [str(video), "--use-groq", "--engine", "tinyasr"],
    )
    assert result.exit_code != 0
    assert "conflicts" in result.output


def test_convert_canonical_json_reattaches_flat_words_to_segments():
    out = convert_raw_tinyasr(
        {
            "language": "fr",
            "text": "Hello world.",
            "words": [
                {"word": "Hello", "start": 0.0, "end": 0.3},
                {"word": "world.", "start": 0.3, "end": 0.6},
            ],
            "segments": [{"start": 0.0, "end": 0.6, "text": "Hello world."}],
        }
    )
    assert [w["word"] for w in out["segments"][0]["words"]] == ["Hello", "world."]
