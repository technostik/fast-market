from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STEP_NAMES = [
    "Remove silence",
    "Extract transcript",
    "Burn subtitles",
    "Generate title & description",
    "Upload to YouTube",
    "Post-publish script",
    "Run transcript script",
]

DEFAULT_VIDEO_SOURCE_PATH = "/home/joriel/Vidéos"
DEFAULT_VIDEO_EXTENSIONS = "mp4,mkv"

# Must match `video burn-subtitles --position` choices. "middle" is the video
# CLI default and the historical middle-centered placement.
SUBTITLE_POSITIONS = ("middle", "bottom", "top", "top-left")
DEFAULT_SUBTITLE_POSITION = "middle"


def normalize_subtitle_position(value: str | None) -> str:
    """Validate a subtitle position against the video CLI choices."""
    position = (value or DEFAULT_SUBTITLE_POSITION).strip().lower()
    if position not in SUBTITLE_POSITIONS:
        raise ValueError(
            f"Unknown subtitle position {value!r}; expected one of {SUBTITLE_POSITIONS}"
        )
    return position


_INTERMEDIATE_RE = re.compile(r"_(nosilence|cut|subtitled|no_signature)$", re.IGNORECASE)

# Ad videos configured for a profile (`short_ad_videos`, one absolute path per
# entry). The run form selects one (`short_ad_video`, persisted per profile) and
# where it is concatenated (`short_ad_placement`):
#   first            -> ad, main content, signature (if any)
#   before_signature -> main content, ad, signature (if any)
AD_PLACEMENTS = ("first", "before_signature")
DEFAULT_AD_PLACEMENT = "first"


def normalize_ad_placement(value: str | None) -> str:
    """Validate the ad placement against the two supported orders."""
    placement = (value or DEFAULT_AD_PLACEMENT).strip().lower().replace("-", "_")
    if placement not in AD_PLACEMENTS:
        raise ValueError(
            f"Unknown ad placement {value!r}; expected one of {AD_PLACEMENTS}"
        )
    return placement


def normalize_ad_videos(values) -> list[str]:
    """Trim, drop blanks and de-duplicate configured ad video paths in order."""
    if isinstance(values, str):
        values = values.splitlines()
    result: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        path = str(raw or "").strip()
        if not path or path in seen:
            continue
        seen.add(path)
        result.append(path)
    return result


def resolve_ad_video(pub_cfg: dict | None, requested: str = "") -> str:
    """Return the ad path for a run, falling back consistently.

    An explicit path wins while it still belongs to the configured list (or the
    list is empty, preserving a legacy single choice). Otherwise use the
    profile's persisted selection, then the first configured ad.
    """
    cfg = pub_cfg or {}
    configured = normalize_ad_videos(cfg.get("short_ad_videos") or [])
    candidate = str(requested or "").strip()
    if candidate and (not configured or candidate in configured):
        return candidate
    stored = str(cfg.get("short_ad_video", "") or "").strip()
    if stored and (not configured or stored in configured):
        return stored
    return configured[0] if configured else ""

# Files produced by the "append signature" step: `no_signature_<title>.mp4`. These
# must never be used as a source video (see pipeline.concat step 3).
_NO_SIGNATURE_RE = re.compile(r"^no_signature_", re.IGNORECASE)


def is_no_signature_source(path) -> bool:
    """True when a path is a `no_signature_*` intermediate file that must not be
    treated as an original source video."""
    return bool(_NO_SIGNATURE_RE.search(Path(path).name))

_STEP_FILE_KEYS: list[list[str]] = [
    ["no_silence", "audio"],
    ["transcript", "transcript_txt"],
    ["subtitled"],
    ["final_video"],
    [],
    [],
    [],
]


@dataclass
class Step:
    name: str
    status: str = "pending"
    output: str = ""
    progress: float | None = None
    start_time: float | None = None
    end_time: float | None = None


@dataclass
class Job:
    job_id: str
    source: str
    prompt_title: str
    prompt_summary: str
    do_remove_silence: bool
    do_burn_subtitles: bool
    language: str
    model: str
    privacy: str
    subtitle_position: str = DEFAULT_SUBTITLE_POSITION
    title_override: str = ""
    profile: str = ""
    transcript_mode: str = "normal"
    prompt_check: str = ""
    description_prefix: str = ""
    # Per-job "Advertise" choice: when True the profile's ad message
    # (``short_pub_message``) opens the description and the pinned comment, and
    # the selected ad video (if any) is concatenated to the published video.
    # The config holds the list of ads; the item snapshots which one to use.
    do_add_pub: bool = False
    ad_video: str = ""
    ad_placement: str = DEFAULT_AD_PLACEMENT
    skip_upload: bool = False
    use_modal: bool = True
    do_normalize_volume: bool = False
    do_charisma: bool = True
    do_add_signature: bool = True
    do_ignore_post_publish: bool = False
    # None = follow the profile's publish config, True/False = explicit choice
    # from the run form (an unticked box must really disable the comment).
    do_pinned_comment: bool | None = None
    pinned_comment_text: str = ""
    # Telegram alert after a successful upload. Tri-state like the pinned
    # comment: None = follow the profile's config, True/False = run-form choice.
    do_telegram_alert: bool | None = None
    telegram_alert_sent: bool = False
    # Index the uploaded video in the corpus (URL, title, description,
    # transcript) right after a successful upload. The run form checks it by
    # default; failures are warnings only.
    do_add_to_corpus: bool = True
    corpus_video_id: str = ""
    corpus_handle: str = ""
    cut_time: str = ""
    source_urls: list[str] = field(default_factory=list)
    stop_requested: bool = False
    steps: list[Step] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    title: str = ""
    description: str = ""
    # LLM description before the channel signature is appended. Persisted in the
    # meta log so a re-upload can re-apply *another* profile's signature.
    description_raw: str = ""
    transcript_text: str = ""
    check_result: str | None = None
    status: str = "running"
    video_url: str = ""
    studio_url: str = ""
    pinned_comment_id: str = ""
    pinned_comment_url: str = ""
    modal_url: str = ""
    start_time: float = field(default_factory=time.time)
    end_time: float | None = None
    # Duration (seconds) of the final video that will be uploaded to YouTube,
    # measured right before the upload step runs. Includes the signature outro.
    upload_duration_seconds: float | None = None
    # Duration (seconds) of the clip after cut and silence removal, before the
    # signature outro is appended. This is what the finished pool row shows.
    trimmed_duration_seconds: float | None = None
    # True only for jobs created by the run form / pool item, i.e. the jobs that
    # own the do_remove_silence / do_burn_subtitles / use_modal choices. Resume,
    # redo post-publish and re-upload keep the values recorded by the first run.
    record_processing_options: bool = False

    def to_dict(self) -> dict[str, Any]:
        now = time.time()
        job_elapsed = (self.end_time - self.start_time) if self.end_time else (now - self.start_time)
        return {
            "job_id": self.job_id,
            "source": self.source,
            "status": self.status,
            "video_url": self.video_url,
            "studio_url": self.studio_url,
            "pinned_comment_id": self.pinned_comment_id,
            "pinned_comment_url": self.pinned_comment_url,
            "modal_url": self.modal_url,
            "title": self.title,
            "description": self.description,
            "transcript_text": self.transcript_text,
            "check_result": self.check_result,
            "do_add_to_corpus": self.do_add_to_corpus,
            "corpus_handle": self.corpus_handle,
            "telegram_alert_sent": self.telegram_alert_sent,
            "files": self.files,
            "start_time": self.start_time,
            "elapsed_seconds": round(job_elapsed, 1),
            "upload_duration_seconds": self.upload_duration_seconds,
            "trimmed_duration_seconds": self.trimmed_duration_seconds,
            "steps": [
                {
                    "name": s.name,
                    "status": s.status,
                    "output": s.output,
                    "progress": s.progress,
                    "start_time": s.start_time,
                    "elapsed_seconds": (
                        round(s.end_time - s.start_time, 1) if s.start_time and s.end_time
                        else round(now - s.start_time, 1) if s.start_time
                        else None
                    ),
                    "output_files": [
                        {"path": self.files[k], "name": Path(self.files[k]).name}
                        for k in _STEP_FILE_KEYS[i]
                        if k in self.files and self.files[k]
                    ],
                }
                for i, s in enumerate(self.steps)
            ],
        }
