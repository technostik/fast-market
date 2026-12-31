"""TinyASR local STT engine + converter to the fast-market transcript schema.

TinyASR (https://github.com/dkaraush/tinyasr, models on
https://huggingface.co/TelegramMessenger/TinyASR) is a Rust library with a C
API. We build a tiny native helper (tools/tinyasr-run/build.sh) and drive it
from Python with raw 16 kHz mono float32 PCM extracted by ffmpeg.

The native helper emits JSON words with timestamps; `convert_raw_tinyasr`
turns that into the canonical schema shared by sound-cli and video-cli:

    {"language": "fr", "text": "...",
     "words": [{"word": "...", "start": 1.0, "end": 1.2}, ...],
     "segments": [{"start": 0.0, "end": 2.0, "text": "...",
                   "words": [...]}, ...]}

The ASS/SRT/TXT writers already exist in video-cli and consume `segments`.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

HF_BASE = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/main"

# Supported language -> model file (TinyASR packs are multilingual).
LANGUAGE_MODELS = {
    "fr": "fr-de.tzf",
    "de": "fr-de.tzf",
    "en": "en-es-it-pt.tzf",
    "es": "en-es-it-pt.tzf",
    "it": "en-es-it-pt.tzf",
    "pt": "en-es-it-pt.tzf",
}
AUTO_CANDIDATES = ("fr", "en")

# HF asset name -> uncompressed local name
ASSETS = {
    "fr-de.tzf": "models/fr-de.tzf.gz",
    "en-es-it-pt.tzf": "models/en-es-it-pt.tzf.gz",
    "silero_vad.onnx": "models/silero_vad.onnx.gz",
    "tinylid.bin": "models/tinylid.bin.gz",
    "tinypar.tpar": "models/tinypar.tpar.gz",
}


class TinyASRError(RuntimeError):
    """Raised for any TinyASR setup or inference failure."""


def _cache_root(model_dir: str | None = None) -> Path:
    if model_dir:
        return Path(model_dir).expanduser()
    env_dir = os.environ.get("TINYASR_MODEL_DIR", "")
    if env_dir:
        return Path(env_dir).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(xdg) / "fast-market" / "stt" / "tinyasr" / "models"


def find_binary(binary: str | None = None) -> str:
    """Locate the tinyasr-run native helper."""
    candidates: list[str] = []
    if binary:
        candidates.append(str(Path(binary).expanduser()))
    env_bin = os.environ.get("TINYASR_RUN_BIN", "")
    if env_bin:
        candidates.append(str(Path(env_bin).expanduser()))
    found = shutil.which("tinyasr-run")
    if found:
        candidates.append(found)
    xdg = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    candidates.append(str(Path(xdg) / "fast-market" / "stt" / "tinyasr" / "bin" / "tinyasr-run"))
    candidates.append(str(Path.home() / ".cache" / "fast-market" / "stt" / "tinyasr" / "bin" / "tinyasr-run"))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise TinyASRError(
        "tinyasr-run binary not found. Build it with: "
        "bash tools/tinyasr-run/build.sh (requires Rust/cargo)."
    )


def _download_decompress(asset: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 0:
        return
    rel = ASSETS.get(asset)
    if not rel:
        raise TinyASRError(f"unknown TinyASR asset: {asset}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"{HF_BASE}/{rel}"
    tmp = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(url, timeout=120) as resp, tmp.open("wb") as raw:
            with gzip.GzipFile(fileobj=resp) as gz:
                shutil.copyfileobj(gz, raw, length=1024 * 1024)
        tmp.replace(dest)
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        raise TinyASRError(f"failed to download TinyASR asset {asset} from {url}: {exc}") from exc


def ensure_assets(
    language: str,
    auto: bool,
    model_dir: str | None = None,
    para: bool = False,
) -> dict[str, Path]:
    """Download missing model files and return absolute paths."""
    root = _cache_root(model_dir)
    model_file = LANGUAGE_MODELS.get(language)
    if not model_file:
        supported = ", ".join(sorted(LANGUAGE_MODELS))
        raise TinyASRError(f"TinyASR does not support language {language!r} (supported: {supported})")
    paths = {
        "vad": root / "silero_vad.onnx",
        "asr": root / model_file,
    }
    _download_decompress("silero_vad.onnx", paths["vad"])
    _download_decompress(model_file, paths["asr"])
    if auto:
        paths["lid"] = root / "tinylid.bin"
        _download_decompress("tinylid.bin", paths["lid"])
    if para:
        paths["para"] = root / "tinypar.tpar"
        _download_decompress("tinypar.tpar", paths["para"])
    return paths


def extract_pcm16k(src: str) -> str:
    """Extract 16 kHz mono float32le PCM to a temporary file; return its path."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TinyASRError("ffmpeg not found in PATH — required to extract audio for transcription.")
    tmp = tempfile.NamedTemporaryFile(suffix=".f32", delete=False)
    tmp.close()
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000",
                "-f", "f32le", "-acodec", "pcm_f32le", tmp.name,
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise TinyASRError(f"ffmpeg failed to extract audio: {proc.stderr[-500:]}")
    except Exception:
        Path(tmp.name).unlink(missing_ok=True)
        raise
    return tmp.name


def _run_binary(binary: str, args: list[str]) -> dict:
    proc = subprocess.run([binary, *args], capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise TinyASRError(f"tinyasr-run failed: {detail or 'unknown error'}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise TinyASRError(f"tinyasr-run returned invalid JSON: {exc}") from exc


def detect_language(
    pcm_path: str,
    candidates: tuple[str, ...] | list[str] = AUTO_CANDIDATES,
    model_dir: str | None = None,
    binary: str | None = None,
) -> tuple[str, float]:
    """Run tinylid on raw 16 kHz f32le PCM restricted to `candidates`."""
    bin_path = find_binary(binary)
    root = _cache_root(model_dir)
    vad = root / "silero_vad.onnx"
    lid = root / "tinylid.bin"
    _download_decompress("silero_vad.onnx", vad)
    _download_decompress("tinylid.bin", lid)
    payload = _run_binary(
        bin_path,
        [
            "--detect",
            "--lid", str(lid),
            "--vad", str(vad),
            "--candidates", ",".join(candidates),
            "--input", pcm_path,
        ],
    )
    lang = str(payload.get("language", "")).lower()
    if not lang:
        raise TinyASRError("tinylid did not detect a language")
    return lang, float(payload.get("p", 0.0))


def transcribe_raw(
    path: str,
    language: str = "auto",
    model_dir: str | None = None,
    binary: str | None = None,
    beam: int = 4,
    threads: int | None = None,
    para: bool = False,
    progress_cb=None,
) -> dict:
    """Transcribe with TinyASR and return its native raw JSON payload."""
    bin_path = find_binary(binary)
    requested = (language or "auto").strip().lower()
    auto = requested in ("auto", "")
    pcm_path = extract_pcm16k(path)
    try:
        detected = requested
        if auto:
            detected, _ = detect_language(pcm_path, AUTO_CANDIDATES, model_dir, bin_path)
        assets = ensure_assets(detected, auto=auto, model_dir=model_dir, para=para)
        if progress_cb:
            try:
                progress_cb(10, 100)
            except Exception:
                pass
        n_threads = threads if threads and threads > 0 else min(4, os.cpu_count() or 1)
        args = [
            "--asr", str(assets["asr"]),
            "--vad", str(assets["vad"]),
            "--lang", detected,
            "--beam", str(max(1, int(beam))),
            "--threads", str(n_threads),
            "--input", pcm_path,
        ]
        if para and "para" in assets:
            args += ["--para", str(assets["para"])]
        raw = _run_binary(bin_path, args)
        raw.setdefault("language", detected)
        if progress_cb:
            try:
                progress_cb(100, 100)
            except Exception:
                pass
        return raw
    finally:
        Path(pcm_path).unlink(missing_ok=True)


_SENTENCE_END = (".", "!", "?", "…")


def _norm_word(entry: dict) -> dict | None:
    if not isinstance(entry, dict):
        return None
    text = entry.get("text", entry.get("word", ""))
    text = str(text or "").strip()
    if not text:
        return None
    try:
        start = float(entry.get("start"))
        end = float(entry.get("end"))
    except (TypeError, ValueError):
        return None
    if end <= start:
        end = start + 0.001
    return {
        "word": text,
        "start": round(start, 4),
        "end": round(end, 4),
        "join": bool(entry.get("join", False)),
    }


def _join_words(words: list[dict]) -> str:
    text = ""
    for i, w in enumerate(words):
        if i > 0 and not w.get("join"):
            text += " "
        text += w["word"]
    return text.strip()


def _group_words(words: list[dict], max_chars: int = 120, pause: float = 0.8) -> list[dict]:
    """Fallback segmentation when a raw payload has words but no segments."""
    segments: list[dict] = []
    current: list[dict] = []

    def flush() -> None:
        nonlocal current
        if not current:
            return
        text = _join_words(current)
        segments.append({
            "start": current[0]["start"],
            "end": current[-1]["end"],
            "text": text,
            "words": current,
        })
        current = []

    for word in words:
        if current:
            gap = word["start"] - current[-1]["end"]
            candidate = _join_words([*current, word])
            if gap > pause or len(candidate) > max_chars:
                flush()
        current.append(word)
        if word["word"].endswith(_SENTENCE_END) and len(_join_words(current)) >= 20:
            flush()
    flush()
    return segments


def convert_raw_tinyasr(raw: dict | list, language: str | None = None) -> dict:
    """Convert TinyASR native JSON into the canonical fast-market transcript.

    Accepts the runner output (`segments` with `words`, or flat `words`) and
    returns `{language, text, words, segments}` with `{word, start, end}` words.
    """
    if isinstance(raw, list):
        raw = {"words": raw}
    if not isinstance(raw, dict):
        raise TinyASRError("TinyASR raw transcript must be a JSON object or array")

    segments_in = raw.get("segments") or []
    flat_words_in = raw.get("words") or []

    result_segments: list[dict] = []
    if isinstance(segments_in, list) and segments_in:
        for seg in segments_in:
            if not isinstance(seg, dict):
                continue
            raw_words = seg.get("words")
            words: list[dict] = []
            if isinstance(raw_words, list):
                for entry in raw_words:
                    w = _norm_word(entry)
                    if w:
                        words.append(w)
            start = seg.get("start")
            end = seg.get("end")
            text = str(seg.get("text", "") or "").strip()
            if words:
                if start is None:
                    start = words[0]["start"]
                if end is None:
                    end = words[-1]["end"]
                if not text:
                    text = _join_words(words)
            else:
                try:
                    start = float(start)
                    end = float(end)
                except (TypeError, ValueError):
                    continue
                if end <= start:
                    end = start + 0.001
            if not text:
                continue
            result_segments.append({
                "start": round(float(start), 4),
                "end": round(float(end), 4),
                "text": text,
                "words": words,
            })
    else:
        words = [w for entry in flat_words_in if (w := _norm_word(entry))]
        result_segments = _group_words(words)

    if not result_segments and flat_words_in:
        words = [w for entry in flat_words_in if (w := _norm_word(entry))]
        result_segments = _group_words(words)

    # Canonical JSON (e.g. video-cli -f json) keeps segments without inline words
    # and a flat `words` array; re-attach words to their segments for karaoke ASS.
    flat_norm = [w for entry in flat_words_in if (w := _norm_word(entry))]
    if flat_norm and any(not seg.get("words") for seg in result_segments):
        idx = 0
        for i, seg in enumerate(result_segments):
            if seg.get("words"):
                continue
            seg_words = []
            is_last = i == len(result_segments) - 1
            while idx < len(flat_norm):
                w = flat_norm[idx]
                if w["start"] < seg["start"] - 0.01 and not is_last:
                    idx += 1
                    continue
                if w["start"] <= seg["end"] + 0.001 or is_last:
                    seg_words.append(w)
                    idx += 1
                else:
                    break
            if seg_words:
                seg["words"] = seg_words
                if not seg.get("text"):
                    seg["text"] = _join_words(seg_words)

    # Deduplicate/normalize flat words while preserving the segment grouping.
    flat_words: list[dict] = []
    for seg in result_segments:
        for w in seg.get("words", []):
            flat_words.append({"word": w["word"], "start": w["start"], "end": w["end"]})

    text = " ".join(seg["text"].strip() for seg in result_segments if seg["text"].strip()).strip()
    if not text:
        raw_text = str(raw.get("text", "") or "").strip()
        text = raw_text
    lang = (language or raw.get("language") or "").strip().lower()
    return {
        "language": lang,
        "text": text,
        "words": flat_words,
        "segments": [
            {
                "start": seg["start"],
                "end": seg["end"],
                "text": seg["text"],
                "words": seg.get("words", []),
            }
            for seg in result_segments
        ],
    }


def transcribe_tinyasr(
    path: str,
    language: str = "auto",
    model_dir: str | None = None,
    binary: str | None = None,
    beam: int = 4,
    threads: int | None = None,
    para: bool = False,
    progress_cb=None,
) -> dict:
    """Transcribe a media file locally with TinyASR (canonical transcript dict)."""
    raw = transcribe_raw(
        path,
        language=language,
        model_dir=model_dir,
        binary=binary,
        beam=beam,
        threads=threads,
        para=para,
        progress_cb=progress_cb,
    )
    return convert_raw_tinyasr(raw, language=language if language not in ("auto", "", None) else None)


def settings_from_config(config: dict | None) -> dict:
    """Extract TinyASR options from a tool config dict (`transcribe.tinyasr`)."""
    cfg = (config or {}) if isinstance(config, dict) else {}
    tr = cfg.get("transcribe", cfg) if isinstance(cfg.get("transcribe"), dict) else cfg
    tiny = tr.get("tinyasr", {}) if isinstance(tr, dict) else {}
    if not isinstance(tiny, dict):
        tiny = {}
    return {
        "binary": tiny.get("binary"),
        "model_dir": tiny.get("model_dir"),
        "beam": int(tiny.get("beam", 4) or 4),
        "threads": tiny.get("threads"),
        "para": bool(tiny.get("para", False)),
    }
