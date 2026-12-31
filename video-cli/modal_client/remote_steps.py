from __future__ import annotations

import modal
from modal_client.app import app, base_image


class SilentVideoError(RuntimeError):
    """Raised when a video has no detectable audio (silent mic)."""
    def __init__(self, path: str):
        super().__init__(f"Silent video — no non-silent segments detected: {path}")
        self.path = path


def _run_media_pipeline_impl(
    video_bytes: bytes,
    video_name: str,
    do_remove_silence: bool = True,
    threshold: float = -65.0,
    min_silence_duration: float = 150.0,
    do_transcribe: bool = True,
    ass_bytes: bytes | None = None,
    do_burn_subtitles: bool = True,
    language: str = "fr",
    model_size: str = "medium",
    subtitle_size: int = 96,
    use_groq: bool = False,
    subtitle_position: str = "middle",
) -> dict:
    """
    Run up to three media processing steps inside one Modal container:
      0. Remove silence (moviepy)
      1. Transcribe to ASS karaoke (faster-whisper)
      2. Burn subtitles (ffmpeg)

    Pass ass_bytes + do_transcribe=False to skip transcription and use an
    existing subtitle file (resume-from-step-2 case).

    Returns:
      video_bytes      - final processed video
      video_name       - filename of the output video
      ass_bytes        - ASS subtitle file bytes (empty if not produced)
      ass_txt          - plain-text transcript (empty if not produced)
      original_duration - seconds before silence removal (None if skipped)
      final_duration   - seconds after silence removal (None if skipped)
    """
    import os
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmpdir:
        stem = Path(video_name).stem

        input_path = os.path.join(tmpdir, video_name)
        with open(input_path, "wb") as f:
            f.write(video_bytes)

        current_path = input_path
        original_duration = None
        final_duration = None

        # ── Step 0: Remove silence ────────────────────────────────────────────
        if do_remove_silence:
            out_path = os.path.join(tmpdir, f"{stem}_nosilence.mp4")
            current_path, original_duration, final_duration = _remove_silence(
                current_path, out_path, threshold, min_silence_duration
            )
            # Stop before the expensive steps when this is not a Short. Callers
            # that only remove silence (do_transcribe/do_burn both false) still
            # return the trimmed file.
            if (
                final_duration is not None
                and final_duration > 180.0
                and (do_transcribe or do_burn_subtitles)
            ):
                with open(current_path, "rb") as f:
                    silenced = f.read()
                return {
                    "video_bytes": silenced,
                    "video_name": Path(current_path).name,
                    "ass_bytes": b"",
                    "ass_txt": "",
                    "original_duration": original_duration,
                    "final_duration": final_duration,
                    "stopped": True,
                    "error": (
                        f"Pipeline stopped: video length {final_duration:.0f}s exceeds "
                        "180s Shorts limit. Not a Short."
                    ),
                }

        # ── Step 1: Transcribe → ASS ──────────────────────────────────────────
        ass_path = os.path.join(tmpdir, f"{stem}.ass")
        if do_transcribe:
            if use_groq:
                groq_api_key = os.environ.get("GROQ_API_KEY", "")
                _groq_transcribe_to_ass(current_path, ass_path, language, groq_api_key, subtitle_size)
            else:
                _transcribe_to_ass(current_path, ass_path, language, model_size, subtitle_size)
        elif ass_bytes:
            with open(ass_path, "wb") as f:
                f.write(ass_bytes)

        # ── Step 2: Burn subtitles ────────────────────────────────────────────
        if do_burn_subtitles and os.path.exists(ass_path):
            out_path = os.path.join(tmpdir, f"{stem}_subtitled.mp4")
            _burn_subtitles(current_path, ass_path, out_path, subtitle_size, subtitle_position)
            current_path = out_path

        # ── Collect outputs ───────────────────────────────────────────────────
        with open(current_path, "rb") as f:
            out_video_bytes = f.read()

        out_ass_bytes = b""
        if os.path.exists(ass_path):
            with open(ass_path, "rb") as f:
                out_ass_bytes = f.read()

        ass_txt = _ass_to_plain_text(out_ass_bytes.decode("utf-8", errors="replace")) if out_ass_bytes else ""

        return {
            "video_bytes": out_video_bytes,
            "video_name": Path(current_path).name,
            "ass_bytes": out_ass_bytes,
            "ass_txt": ass_txt,
            "original_duration": original_duration,
            "final_duration": final_duration,
        }


@app.function(image=base_image, timeout=1800, secrets=[modal.Secret.from_dotenv()])
def run_media_pipeline(
    video_bytes: bytes,
    video_name: str,
    do_remove_silence: bool = True,
    threshold: float = -65.0,
    min_silence_duration: float = 150.0,
    do_transcribe: bool = True,
    ass_bytes: bytes | None = None,
    do_burn_subtitles: bool = True,
    language: str = "fr",
    model_size: str = "medium",
    subtitle_size: int = 96,
    use_groq: bool = False,
) -> dict:
    return _run_media_pipeline_impl(
        video_bytes, video_name, do_remove_silence, threshold, min_silence_duration,
        do_transcribe, ass_bytes, do_burn_subtitles, language, model_size, subtitle_size, use_groq
    )


@app.function(image=base_image, timeout=1800, secrets=[modal.Secret.from_dotenv()])
def remote_remove_silence(video_bytes: bytes, video_name: str, threshold: float = -65.0, min_silence_duration: float = 150.0) -> dict:
    return _run_media_pipeline_impl(
        video_bytes,
        video_name,
        do_remove_silence=True,
        threshold=threshold,
        min_silence_duration=min_silence_duration,
        do_transcribe=False,
        ass_bytes=None,
        do_burn_subtitles=False,
    )


_TINYASR_MODELS_DIR = "/root/.cache/fast-market/stt/tinyasr/models"
_TINYASR_MODEL_BY_LANG = {
    "fr": "fr-de.tzf", "de": "fr-de.tzf",
    "en": "en-es-it-pt.tzf", "es": "en-es-it-pt.tzf",
    "it": "en-es-it-pt.tzf", "pt": "en-es-it-pt.tzf",
}


def _tinyasr_transcribe_segments(input_path: str, language: str) -> tuple[list[dict], str]:
    """Self-contained TinyASR word-level transcription for Modal workers."""
    import json
    import os
    import shutil
    import subprocess
    import tempfile

    binary = shutil.which("tinyasr-run") or "/usr/local/bin/tinyasr-run"
    if not os.path.exists(binary):
        raise RuntimeError("tinyasr-run binary not found in Modal image")
    with tempfile.NamedTemporaryFile(suffix=".f32", delete=False) as tmp:
        pcm_path = tmp.name
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", input_path, "-vn", "-ac", "1", "-ar", "16000",
                "-f", "f32le", "-acodec", "pcm_f32le", pcm_path,
            ],
            check=True, capture_output=True,
        )
        detected = (language or "auto").strip().lower()
        if detected in ("auto", ""):
            proc = subprocess.run(
                [
                    binary, "--detect",
                    "--lid", f"{_TINYASR_MODELS_DIR}/tinylid.bin",
                    "--vad", f"{_TINYASR_MODELS_DIR}/silero_vad.onnx",
                    "--candidates", "fr,en", "--input", pcm_path,
                ],
                capture_output=True, text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"TinyASR language detection failed: {proc.stderr[-500:]}")
            detected = str(json.loads(proc.stdout).get("language", "en")).lower()
        model_file = _TINYASR_MODEL_BY_LANG.get(detected)
        if not model_file:
            raise RuntimeError(f"TinyASR does not support language {detected!r}")
        proc = subprocess.run(
            [
                binary,
                "--asr", f"{_TINYASR_MODELS_DIR}/{model_file}",
                "--vad", f"{_TINYASR_MODELS_DIR}/silero_vad.onnx",
                "--lang", detected,
                "--beam", "4",
                "--threads", str(min(4, os.cpu_count() or 1)),
                "--input", pcm_path,
            ],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"TinyASR failed: {proc.stderr[-500:]}")
        raw = json.loads(proc.stdout)
    finally:
        Path(pcm_path).unlink(missing_ok=True)

    segments: list[dict] = []
    for seg in raw.get("segments", []) or []:
        words = []
        for w in seg.get("words", []) or []:
            text = str(w.get("text", w.get("word", "")) or "").strip()
            if not text:
                continue
            start = float(w.get("start", 0.0))
            end = float(w.get("end", start + 0.001))
            if end <= start:
                end = start + 0.001
            words.append({"word": text, "start": start, "end": end})
        text = str(seg.get("text", "") or "").strip()
        if not words and not text:
            continue
        start = float(seg.get("start", words[0]["start"] if words else 0.0))
        end = float(seg.get("end", words[-1]["end"] if words else start + 0.001))
        if not text:
            text = " ".join(w["word"] for w in words)
        segments.append({"start": start, "end": end, "text": text, "words": words})

    if not segments:
        flat = []
        for w in raw.get("words", []) or []:
            text = str(w.get("text", w.get("word", "")) or "").strip()
            if not text:
                continue
            start = float(w.get("start", 0.0))
            end = float(w.get("end", start + 0.001))
            if end <= start:
                end = start + 0.001
            flat.append({"word": text, "start": start, "end": end})
        if flat:
            segments = [{
                "start": flat[0]["start"],
                "end": flat[-1]["end"],
                "text": str(raw.get("text", "") or " ".join(w["word"] for w in flat)).strip(),
                "words": flat,
            }]
    return segments, detected


def _tinyasr_extract_output(input_path: str, video_name: str, video_bytes: bytes, language: str, subtitle_size: int, output_format: str) -> dict:
    from pathlib import Path as _P

    segments, _ = _tinyasr_transcribe_segments(input_path, language)
    if output_format == "ass":
        out_path = input_path + ".ass"
        _write_karaoke_ass_segments(segments, out_path, subtitle_size)
        with open(out_path, "rb") as f:
            ass_bytes = f.read()
        return {
            "video_bytes": video_bytes,
            "video_name": video_name,
            "ass_bytes": ass_bytes,
            "ass_txt": _ass_to_plain_text(ass_bytes.decode("utf-8", errors="replace")),
            "original_duration": None,
            "final_duration": None,
        }
    if output_format == "srt":
        def fmt_t(sec: float) -> str:
            ms = int(round(sec * 1000))
            h = ms // 3600000; ms %= 3600000
            m = ms // 60000; ms %= 60000
            s = ms // 1000; ms %= 1000
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
        lines = []
        for idx, seg in enumerate(segments, 1):
            lines.append(str(idx))
            lines.append(f"{fmt_t(seg['start'])} --> {fmt_t(seg['end'])}")
            lines.append(str(seg.get("text", "")).strip())
            lines.append("")
        transcript_bytes = ("\n".join(lines).strip() + "\n").encode("utf-8")
    elif output_format == "txt":
        transcript_bytes = ("\n".join(str(s.get("text", "")).strip() for s in segments if s.get("text")).strip() + "\n").encode("utf-8")
    else:
        raise ValueError(f"unsupported output_format: {output_format}")
    return {
        "video_bytes": video_bytes,
        "video_name": video_name,
        "ass_bytes": b"",
        "transcript_bytes": transcript_bytes,
        "ass_txt": transcript_bytes.decode("utf-8", errors="replace"),
        "original_duration": None,
        "final_duration": None,
    }


@app.function(image=base_image, timeout=1800, secrets=[modal.Secret.from_dotenv()])
def remote_extract_transcript(
    video_bytes: bytes,
    video_name: str,
    language: str = "fr",
    model_size: str = "medium",
    subtitle_size: int = 96,
    use_groq: bool = False,
    output_format: str = "ass",
    engine: str = "local",
) -> dict:
    import os
    import tempfile

    effective_engine = engine or ("groq" if use_groq else "local")
    if effective_engine == "tinyasr":
        with tempfile.TemporaryDirectory() as tmpdir:
            input_path = os.path.join(tmpdir, video_name)
            with open(input_path, "wb") as f:
                f.write(video_bytes)
            return _tinyasr_extract_output(
                input_path, video_name, video_bytes, language, subtitle_size, output_format
            )
    if output_format == "ass":
        return _run_media_pipeline_impl(
            video_bytes,
            video_name,
            do_remove_silence=False,
            do_transcribe=True,
            ass_bytes=None,
            do_burn_subtitles=False,
            language=language,
            model_size=model_size,
            subtitle_size=subtitle_size,
            use_groq=use_groq,
        )

    import os
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmpdir:
        input_path = os.path.join(tmpdir, video_name)
        with open(input_path, "wb") as f:
            f.write(video_bytes)
        output_path = os.path.join(tmpdir, f"{Path(video_name).stem}.{output_format}")
        if output_format == "srt":
            _transcribe_to_srt(input_path, output_path, language, model_size)
        elif output_format == "txt":
            _transcribe_to_txt(input_path, output_path, language, model_size)
        else:
            raise ValueError(f"unsupported output_format: {output_format}")
        with open(output_path, "rb") as f:
            transcript_bytes = f.read()
        text = transcript_bytes.decode("utf-8", errors="replace")
        return {
            "video_bytes": video_bytes,
            "video_name": video_name,
            "ass_bytes": b"",
            "transcript_bytes": transcript_bytes,
            "ass_txt": text,
            "original_duration": None,
            "final_duration": None,
        }


@app.function(image=base_image, timeout=1800, secrets=[modal.Secret.from_dotenv()])
def remote_burn_subtitles(
    video_bytes: bytes,
    video_name: str,
    ass_bytes: bytes,
    subtitle_size: int = 96,
    subtitle_position: str = "middle",
) -> dict:
    return _run_media_pipeline_impl(
        video_bytes,
        video_name,
        do_remove_silence=False,
        do_transcribe=False,
        ass_bytes=ass_bytes,
        do_burn_subtitles=True,
        subtitle_size=subtitle_size,
        subtitle_position=subtitle_position,
    )


@app.function(image=base_image, timeout=1800, secrets=[modal.Secret.from_dotenv()])
def remote_concat_videos(video_bytes_list: list[bytes], video_names: list[str]) -> dict:
    import os
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmpdir:
        paths = []
        for vb, name in zip(video_bytes_list, video_names):
            p = os.path.join(tmpdir, name)
            with open(p, "wb") as f:
                f.write(vb)
            paths.append(p)
        out_path = os.path.join(tmpdir, f"{Path(video_names[0]).stem}_concat.mp4")
        _concat_videos(paths, out_path)
        with open(out_path, "rb") as f:
            out_bytes = f.read()
        return {"video_bytes": out_bytes, "video_name": Path(out_path).name}


# ── Helpers (run on the Modal worker) ────────────────────────────────────────

def _packet_end_seconds(path: str, stream: str) -> float | None:
    import subprocess

    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", stream,
            "-show_entries", "packet=pts_time,duration_time",
            "-of", "csv=p=0",
            str(path),
        ],
        capture_output=True, text=True,
    )
    end = None
    for line in result.stdout.splitlines():
        parts = line.strip().split(",")
        if not parts or not parts[0]:
            continue
        try:
            pts = float(parts[0])
        except ValueError:
            continue
        extra = 0.0
        if len(parts) > 1 and parts[1] not in ("", "N/A"):
            try:
                extra = float(parts[1])
            except ValueError:
                extra = 0.0
        if extra < 0:
            extra = 0.0
        edge = pts + extra
        end = edge if end is None else max(end, edge)
    return end if end is not None and end > 0 else None


def _parse_rate(text: str) -> float | None:
    try:
        num, _, den = text.strip().partition("/")
        num_f, den_f = float(num), float(den)
    except ValueError:
        return None
    if den_f == 0 or num_f <= 0:
        return None
    return num_f / den_f


def _probe_frame_rates(path: str) -> tuple[float | None, float | None]:
    import subprocess

    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=r_frame_rate,avg_frame_rate",
                "-of", "csv=p=0",
                str(path),
            ],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        return None, None
    parts = result.stdout.strip().split(",")
    r_frame_rate = _parse_rate(parts[0]) if len(parts) > 0 else None
    avg_frame_rate = _parse_rate(parts[1]) if len(parts) > 1 else None
    return r_frame_rate, avg_frame_rate


def _container_fps_override(
    r_frame_rate: float | None, avg_frame_rate: float | None
) -> float | None:
    """Mirror of the local VFR guard (see commands.media_open)."""
    if r_frame_rate is None or avg_frame_rate is None:
        return None
    if abs(avg_frame_rate - r_frame_rate) / r_frame_rate > 0.05:
        return r_frame_rate
    return None


def _apply_vfr_fps_override(filename: str, clip):
    import sys
    from pathlib import Path

    override = _container_fps_override(*_probe_frame_rates(filename))
    if override is not None:
        print(
            f"VFR content detected in {Path(filename).name}; "
            f"using container frame rate ({override:.2f} fps) instead of "
            f"{clip.fps:.2f} fps.",
            file=sys.stderr,
        )
        clip.fps = override
        if getattr(clip, "reader", None) is not None:
            clip.reader.fps = override
    return clip


def _open_video_clip(filename: str):
    """MoviePy open that survives Chrome WebM ``Duration: N/A``.

    Self-contained for the Modal worker. The local copy is
    ``commands.media_open.open_video_clip``.
    """
    import sys
    from pathlib import Path

    import moviepy.audio.io.readers as audio_readers
    import moviepy.video.io.ffmpeg_reader as video_reader
    from moviepy import VideoFileClip

    try:
        return _apply_vfr_fps_override(filename, VideoFileClip(filename))
    except OSError as exc:
        if "Duration: N/A" not in str(exc):
            raise
        print(
            f"Container duration is missing for {Path(filename).name}; "
            "reading packet timestamps...",
            file=sys.stderr,
        )
        ends = [
            end for end in (
                _packet_end_seconds(filename, "v:0"),
                _packet_end_seconds(filename, "a:0"),
            )
            if end is not None
        ]
        if not ends:
            raise RuntimeError(
                f"ffmpeg reported Duration: N/A for {filename} and no packet "
                "timestamps were found."
            ) from exc
        duration = min(ends)
        original_video = video_reader.ffmpeg_parse_infos
        original_audio = audio_readers.ffmpeg_parse_infos

        def parse(filename, check_duration=True, fps_source="fps", decode_file=False, print_infos=False):
            infos = original_video(
                filename,
                check_duration=False,
                fps_source=fps_source,
                decode_file=False,
                print_infos=print_infos,
            )
            infos["duration"] = duration
            if infos.get("video_found"):
                infos["video_duration"] = duration
                infos["video_n_frames"] = int(duration * (infos.get("video_fps") or 0))
            return infos

        video_reader.ffmpeg_parse_infos = parse
        audio_readers.ffmpeg_parse_infos = parse
        try:
            return _apply_vfr_fps_override(filename, VideoFileClip(filename))
        finally:
            video_reader.ffmpeg_parse_infos = original_video
            audio_readers.ffmpeg_parse_infos = original_audio


def _remove_silence(
    input_path: str,
    output_path: str,
    threshold: float,
    min_silence_duration: float = 150.0,
) -> tuple[str, float, float]:
    """Modal worker: cut silences longer than min_silence_duration (ms) down to exactly
    that value (half on each side); shorter/equal silences kept in full."""
    import os
    import shutil

    import numpy as np
    from moviepy import concatenate_videoclips

    video = _open_video_clip(input_path)
    original_duration = video.duration
    audio_array = video.audio.to_soundarray(fps=video.audio.fps)
    if len(audio_array.shape) > 1:
        audio_array = np.mean(audio_array, axis=1).astype(np.float32)

    segments = _detect_silence_segments(audio_array, video.audio.fps, threshold)
    if not segments:
        video.close()
        raise SilentVideoError(input_path)

    # Silences longer than min_silence_duration are cut down to exactly
    # that value (split evenly on both sides); shorter silences kept in full.
    max_keep = max(min_silence_duration, 0.0) / 1000.0
    kept: list[tuple[float, float]] = []
    last = len(segments) - 1
    for i, (start, end) in enumerate(segments):
        if i == 0:
            prev_end = 0.0
        else:
            prev_end = segments[i - 1][1]
        left_gap = start - prev_end
        if left_gap <= max_keep:
            left = prev_end
        else:
            left = start - max_keep / 2.0
        if i == last:
            next_start = original_duration
        else:
            next_start = segments[i + 1][0]
        right_gap = next_start - end
        if right_gap <= max_keep:
            right = next_start
        else:
            right = end + max_keep / 2.0
        left = max(0.0, left)
        right = min(original_duration, right)
        if kept and left <= kept[-1][1] + 1e-9:
            kept[-1] = (kept[-1][0], max(kept[-1][1], right))
        else:
            kept.append((left, right))

    # Nothing exceeds the threshold: write the input through unchanged.
    if len(kept) == 1 and kept[0][0] <= 1e-6 and kept[0][1] >= original_duration - 1e-6:
        video.close()
        if os.path.abspath(input_path) != os.path.abspath(output_path):
            shutil.copyfile(input_path, output_path)
        return output_path, original_duration, original_duration

    clips = [video.subclipped(start, end) for start, end in kept]
    final = concatenate_videoclips(clips)

    temp_audio = os.path.join(os.path.dirname(os.path.abspath(output_path)), "temp-audio.m4a")
    final.write_videofile(
        output_path,
        codec="libx264",
        audio_codec="aac",
        temp_audiofile=temp_audio,
        remove_temp=True,
        audio_bitrate="192k",
        preset="medium",
    )
    final_duration = final.duration
    video.close()
    final.close()
    for c in clips:
        c.close()
    return output_path, original_duration, final_duration


def _concat_videos(clip_paths: list[str], output_path: str) -> str:
    from moviepy import concatenate_videoclips

    clips = [_open_video_clip(p) for p in clip_paths]
    same_size = len({tuple(c.size) for c in clips}) == 1
    method = "chain" if same_size else "compose"
    final = concatenate_videoclips(clips, method=method)

    import os
    temp_audio = os.path.join(os.path.dirname(os.path.abspath(output_path)), "temp-audio-concat.m4a")
    final.write_videofile(
        output_path,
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
    return output_path


def _detect_silence_segments(
    audio_array,
    sample_rate: int,
    threshold_db: float,
) -> list[tuple[float, float]]:
    import numpy as np

    threshold_amp = 10 ** (threshold_db / 20)
    window_size = int(sample_rate / 30)
    if window_size == 0:
        return []
    num_windows = len(audio_array) // window_size
    if num_windows == 0:
        return []
    audio_array = audio_array[: num_windows * window_size]
    rms = np.array([
        np.sqrt(np.mean(w ** 2))
        for w in np.array_split(audio_array, num_windows)
    ])
    is_non_silent = rms >= threshold_amp
    time_per_window = window_size / sample_rate
    segments: list[tuple[float, float]] = []
    start_idx = None
    for i, active in enumerate(is_non_silent):
        if active and start_idx is None:
            start_idx = i
        elif not active and start_idx is not None:
            segments.append((start_idx * time_per_window, i * time_per_window))
            start_idx = None
    if start_idx is not None:
        segments.append((start_idx * time_per_window, len(is_non_silent) * time_per_window))
    return segments


def _write_karaoke_ass_segments(result_segments: list, output_ass_path: str, subtitle_size: int = 96) -> None:
    import re

    primary_color = "&H0000FF00"
    secondary_color = "&H00FFFFFF"
    outline_color = "&H00000000"
    back_color = "&H00000000"

    ass_content = f"""[Script Info]
Title: Auto Karaoke Subtitles
PlayResX: 1080
PlayResY: 1920
ScriptType: v4.00+
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,{subtitle_size},{primary_color},{secondary_color},{outline_color},{back_color},1,0,0,0,100,100,0,0,1,14,14,10,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def ms_to_ass_time(ms: int) -> str:
        h = ms // 3600000; ms %= 3600000
        m = ms // 60000; ms %= 60000
        s = ms // 1000; cs = (ms % 1000) // 10
        return f"{h}:{m:02d}:{s:02d}:{cs:02d}"

    def build_tagged(wlist: list) -> str:
        parts = []
        for w in wlist:
            dur_cs = int((w["end"] - w["start"]) * 100)
            word = w["word"].strip()
            if word and dur_cs > 0:
                parts.append("{\\k" + str(dur_cs) + "}" + word)
        return " ".join(parts)

    max_chars = 35

    for segment in result_segments:
        start_ms = int(segment["start"] * 1000)
        end_ms = int(segment["end"] * 1000)
        words = segment.get("words", [])

        if not words:
            t0 = ms_to_ass_time(start_ms)
            t1 = ms_to_ass_time(end_ms)
            ass_content += f"Dialogue: 0,{t0},{t1},Default,,0,0,0,,{segment['text']}\n"
            continue

        full_tagged = build_tagged(words)
        clean_text = re.sub(r"\{\\k\d+\}", "", full_tagged).strip()

        if len(clean_text) <= max_chars:
            t0 = ms_to_ass_time(start_ms)
            t1 = ms_to_ass_time(end_ms)
            ass_content += f"Dialogue: 0,{t0},{t1},Default,,0,0,0,,{full_tagged}\n"
        else:
            sub_groups: list = []
            current_group: list = []
            current_length = 0
            current_start = segment["start"]
            for word_info in words:
                word = word_info["word"].strip()
                word_length = len(word) + 1
                if current_length + word_length > max_chars and current_group:
                    sub_groups.append({"words": current_group[:], "start": current_start, "end": word_info["start"]})
                    current_group = [word_info]
                    current_length = word_length
                    current_start = word_info["start"]
                else:
                    current_group.append(word_info)
                    current_length += word_length
            if current_group:
                last_end = current_group[-1]["end"]
                sub_groups.append({"words": current_group, "start": current_start, "end": last_end})

            for group in sub_groups:
                if not group["words"]:
                    continue
                g_start = ms_to_ass_time(int(group["start"] * 1000))
                g_end = ms_to_ass_time(int(group["end"] * 1000))
                group_tagged = build_tagged(group["words"])
                if group_tagged:
                    ass_content += f"Dialogue: 0,{g_start},{g_end},Default,,0,0,0,,{group_tagged}\n"

    with open(output_ass_path, "w", encoding="utf-8") as f:
        f.write(ass_content)


def _transcribe_to_ass(
    input_path: str,
    output_ass_path: str,
    language: str,
    model_size: str,
    subtitle_size: int = 96,
) -> None:
    import re
    from faster_whisper import WhisperModel

    lang = language if language != "auto" else None
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments_iter, _ = model.transcribe(input_path, word_timestamps=True, language=lang)

    result_segments = []
    for seg in segments_iter:
        word_list = [
            {"word": w.word.strip(), "start": w.start, "end": w.end}
            for w in (seg.words or [])
        ]
        result_segments.append({
            "start": seg.start,
            "end": seg.end,
            "text": seg.text.strip(),
            "words": word_list,
        })

    _write_karaoke_ass_segments(result_segments, output_ass_path, subtitle_size)


def _groq_transcribe_to_ass(
    input_path: str,
    output_ass_path: str,
    language: str,
    groq_api_key: str,
    subtitle_size: int = 96,
) -> None:
    import os
    import re
    import subprocess
    import tempfile
    import requests

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False, dir=os.path.dirname(output_ass_path)) as _tmp:
        tmp_audio = _tmp.name

    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", input_path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k", tmp_audio],
            check=True, capture_output=True,
        )
        form_data = [
            ("model", "whisper-large-v3"),
            ("response_format", "verbose_json"),
            ("timestamp_granularities[]", "word"),
            ("timestamp_granularities[]", "segment"),
        ]
        if language and language != "auto":
            form_data.append(("language", language))
        with open(tmp_audio, "rb") as _f:
            resp = requests.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {groq_api_key}"},
                files={"file": (os.path.basename(tmp_audio), _f, "audio/mpeg")},
                data=form_data,
                timeout=120,
            )
        resp.raise_for_status()
        result = resp.json()
    finally:
        try:
            os.unlink(tmp_audio)
        except Exception:
            pass

    flat_words = result.get("words", [])
    raw_segments = result.get("segments", [])

    result_segments = []
    word_idx = 0
    for seg in raw_segments:
        seg_words = []
        while word_idx < len(flat_words):
            w = flat_words[word_idx]
            if w["start"] < seg["end"] - 0.001:
                seg_words.append({"word": w["word"].strip(), "start": w["start"], "end": w["end"]})
                word_idx += 1
            else:
                break
        result_segments.append({"start": seg["start"], "end": seg["end"], "text": seg["text"].strip(), "words": seg_words})
    if word_idx < len(flat_words):
        remaining = flat_words[word_idx:]
        result_segments.append({
            "start": remaining[0]["start"],
            "end": remaining[-1]["end"],
            "text": " ".join(w["word"].strip() for w in remaining),
            "words": [{"word": w["word"].strip(), "start": w["start"], "end": w["end"]} for w in remaining],
        })

    primary_color = "&H0000FF00"
    secondary_color = "&H00FFFFFF"
    outline_color = "&H00000000"
    back_color = "&H00000000"

    ass_content = f"""[Script Info]
Title: Auto Karaoke Subtitles
PlayResX: 1080
PlayResY: 1920
ScriptType: v4.00+
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,{subtitle_size},{primary_color},{secondary_color},{outline_color},{back_color},1,0,0,0,100,100,0,0,1,14,14,10,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def _ms(ms: int) -> str:
        h = ms // 3600000; ms %= 3600000
        m = ms // 60000; ms %= 60000
        s = ms // 1000; cs = (ms % 1000) // 10
        return f"{h}:{m:02d}:{s:02d}:{cs:02d}"

    def _tagged(wlist):
        parts = []
        for w in wlist:
            dur_cs = int((w["end"] - w["start"]) * 100)
            word = w["word"].strip()
            if word and dur_cs > 0:
                parts.append("{\\k" + str(dur_cs) + "}" + word)
        return " ".join(parts)

    max_chars = 35
    for seg in result_segments:
        start_ms = int(seg["start"] * 1000)
        end_ms = int(seg["end"] * 1000)
        words = seg.get("words", [])
        if not words:
            ass_content += f"Dialogue: 0,{_ms(start_ms)},{_ms(end_ms)},Default,,0,0,0,,{seg['text']}\n"
            continue
        full_tagged = _tagged(words)
        clean = re.sub(r"\{\\k\d+\}", "", full_tagged).strip()
        if len(clean) <= max_chars:
            ass_content += f"Dialogue: 0,{_ms(start_ms)},{_ms(end_ms)},Default,,0,0,0,,{full_tagged}\n"
        else:
            sub_groups, cur, cur_len, cur_start = [], [], 0, seg["start"]
            for wi in words:
                wlen = len(wi["word"]) + 1
                if cur_len + wlen > max_chars and cur:
                    sub_groups.append({"words": cur[:], "start": cur_start, "end": wi["start"]})
                    cur, cur_len, cur_start = [wi], wlen, wi["start"]
                else:
                    cur.append(wi); cur_len += wlen
            if cur:
                sub_groups.append({"words": cur, "start": cur_start, "end": cur[-1]["end"]})
            for grp in sub_groups:
                if not grp["words"]:
                    continue
                tagged = _tagged(grp["words"])
                if tagged:
                    ass_content += f"Dialogue: 0,{_ms(int(grp['start']*1000))},{_ms(int(grp['end']*1000))},Default,,0,0,0,,{tagged}\n"

    with open(output_ass_path, "w", encoding="utf-8") as f:
        f.write(ass_content)


def _fmt_srt_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _transcribe_to_srt(input_path: str, output_path: str, language: str, model_size: str) -> None:
    from faster_whisper import WhisperModel

    lang = language if language != "auto" else None
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments_gen, _ = model.transcribe(input_path, language=lang)
    with open(output_path, "w", encoding="utf-8") as f:
        for i, seg in enumerate(segments_gen, 1):
            f.write(f"{i}\n")
            f.write(f"{_fmt_srt_time(seg.start)} --> {_fmt_srt_time(seg.end)}\n")
            f.write(f"{seg.text.strip()}\n\n")


def _transcribe_to_txt(input_path: str, output_path: str, language: str, model_size: str) -> None:
    from faster_whisper import WhisperModel

    lang = language if language != "auto" else None
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments_gen, _ = model.transcribe(input_path, language=lang)
    lines = [seg.text.strip() for seg in segments_gen if seg.text.strip()]
    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _burn_subtitles(
    video_path: str,
    ass_path: str,
    output_path: str,
    subtitle_size: int = 96,
    position: str = "middle",
) -> None:
    import os
    import subprocess

    # Mirror of commands/burn_subtitles/register.py. Alignment is applied to the
    # style line of a rewritten copy rather than force_style: the force_style
    # Alignment field is not interchangeable with the ASS style field on this
    # ffmpeg/libass build. The style value 10 renders top-left, so "middle" (5)
    # is the default that reproduces the historical middle-centered output.
    positions = {"top-left": 10, "top": 8, "middle": 5, "bottom": 2}
    try:
        alignment = positions[position]
    except KeyError:
        raise ValueError(
            f"Unknown subtitle position {position!r}; expected one of {tuple(positions)}"
        ) from None

    with open(ass_path, encoding="utf-8") as handle:
        ass_content = handle.read()

    alignment_index = None
    rewritten = []
    for line in ass_content.splitlines():
        if line.startswith("Format:") and "Alignment" in line and alignment_index is None:
            alignment_index = [part.strip() for part in line.split(",")][1:].index("Alignment")
        if line.startswith("Style:") and alignment_index is not None:
            fields = line.split(",")
            fields[alignment_index + 1] = str(alignment)
            line = ",".join(fields)
        rewritten.append(line)
    if alignment_index is None:
        raise ValueError(
            "ASS file has no style Format line with an Alignment column; "
            "cannot apply a subtitle position"
        )

    import re
    safe_stem = re.sub(r'[^a-zA-Z0-9._-]', '_', ass_path)
    positioned = safe_stem + ".positioned.ass"
    with open(positioned, "w", encoding="utf-8") as handle:
        handle.write("\n".join(rewritten))

    abs_ass = os.path.abspath(positioned).replace("\\", "/").replace(":", "\\:")
    force_style = (
        f"Fontsize={subtitle_size},"
        "MarginL=0,MarginR=0,MarginV=0,"
        "Outline=8,Shadow=14,BackColour=&H80000000&"
    )
    cmd = [
        "ffmpeg", "-y", "-i", video_path,
        "-vf", f"subtitles='{abs_ass}':force_style='{force_style}'",
        "-vcodec", "h264",
        "-acodec", "aac",
        output_path,
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def _ass_to_plain_text(ass_content: str) -> str:
    import re
    lines = []
    for line in ass_content.splitlines():
        if not line.startswith("Dialogue:"):
            continue
        parts = line.split(",", 9)
        if len(parts) < 10:
            continue
        text = parts[9].strip()
        text = re.sub(r"\{[^}]*\}", "", text)
        if text:
            lines.append(text)
    return "\n".join(lines)
