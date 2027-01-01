# video-agent

## Purpose

Provide the `video` command-line interface for local and Modal-based video preparation used by publishing workflows.

## Architecture Overview

```text
video_entry/__init__.py
        |
        v
cli/main.py
  |       |
  |       +--> common.cli.base (shared Click group and global flags)
  |       +--> common.core.registry (command discovery)
  v
commands/<command>/register.py
  |
  +--> local implementation: ffmpeg, MoviePy, faster-whisper, Pillow
  |
  +--> commands/remote.py
          |
          v
      modal_client/app.py
          |
          +--> remote_steps.py (worker-side media functions)
          +--> diagnose.py (remote environment and transfer checks)
```

`video_entry` exposes `cli.main:main`. `cli/main.py` loads commands from `commands/*/register.py`, attempts to load the repository `.env`, and changes the process working directory to the repository root before importing Modal helpers. `common/` is a symlink to the shared fast-market package.

## Essential Components

| Path | Responsibility |
|------|----------------|
| `video_entry/__init__.py` | Package entry point for the `video` executable |
| `cli/main.py` | Creates the `video-agent` Click group, loads `.env`, and registers discovered commands |
| `commands/base.py` | Defines `CommandManifest`, the contract returned by every command registration |
| `commands/remove_silence/` | RMS silence detection and MoviePy re-encoding; `transcript.py` holds the local-only transcript-aware pause logic (pure, unit-tested); `config.py` resolves rhythm params as CLI > video config file > code defaults |
| `commands/extract_transcript/` | Local or Groq transcription to ASS, SRT, TXT, or word-level JSON (`json` and multi-format runs are local-only) |
| `commands/burn_subtitles/` | ffmpeg ASS subtitle burn-in |
| `commands/cut/` | Timestamp parsing and stream-copy trimming |
| `commands/short_extractor/` | 16:9 to 9:16 clip extraction (`stack`, `crop`, or `fit-blur` layout), single range or JSON segment list, H.264/AAC output |
| `commands/concat/` | MoviePy concatenation with H.264/AAC output, or ffmpeg stream copy |
| `commands/audio_tools.py` | Shared audio pipeline for podcast/extract-audio: concat (`-vn`, stream copy), RMS silence trim, `prepare_audio` |
| `commands/podcast/` | Audio merge, silence removal, and a looped background video in one command |
| `commands/extract_audio/` | Audio-track extraction to OGG after the same merge/silence pipeline (video track ignored) |
| `commands/duration/` | `ffprobe` duration reporting |
| `commands/assemble/` | Still-image and audio Ken Burns rendering |
| `commands/generate/` | fal.ai cloud text/image-to-video (`register.py`, `fal.py` queue client, `models.py` catalog + discovery) |
| `commands/lipsync/` | Offline photo lip-sync (`register.py`, `sadtalker.py` backend: isolated venv + subprocess) |
| `commands/pipeline/` | Combined silence removal, ASS transcription, and subtitle burn-in |
| `commands/modal_diagnose/` | Modal connectivity, environment, transfer, and full-pipeline checks |
| `commands/remote.py` | Local subprocess-facing bridge to the granular Modal functions |
| `modal_client/app.py` | Modal app, image definition, model preloading, and cancellable call helper |
| `modal_client/remote_steps.py` | Worker-side implementations of media operations |
| `modal_client/diagnose.py` | Remote environment inspection and file round-trip functions |
| `tests/` | Cut, duration, transcription, silence, and subtitle regression tests |

## Core Responsibilities

- Discover and attach every command that exposes a `register(plugin_manifests)` function returning `CommandManifest`.
- Provide the local media operations used directly by people and by `webux-cli` subprocess pipelines.
- Preserve a scripting boundary: status and progress go to stderr; final paths, numeric results, and JSON results go to stdout.
- Route supported operations to Modal without changing their input/output file contract.
- Keep combined-pipeline execution separate from granular execution so publishing jobs can retry or resume stages independently.
- Use the same command names and option contracts in local and remote modes.

## Command Contracts

| Command | Local implementation | Remote implementation |
|---------|----------------------|-----------------------|
| `remove-silence` | `commands/remove_silence/register.py` | `remote_remove_silence` (default path only; `--use-transcript`/`--dry-run` are local-only) |
| `extract-transcript` | `commands/extract_transcript/register.py` | `remote_extract_transcript` (ass/srt/txt only; `-f json` and multi-format runs are local-only) |
| `burn-subtitles` | `commands/burn_subtitles/register.py` | `remote_burn_subtitles` |
| `concat` | `commands/concat/register.py` | `remote_concat_videos` |
| `podcast` | `commands/podcast/register.py` | none (local only) |
| `extract-audio` | `commands/extract_audio/register.py` | none (local only) |
| `pipeline` | `commands/pipeline/register.py` | `run_media_pipeline` |
| `cut` | `commands/cut/register.py` | none |
| `short-extractor` | `commands/short_extractor/register.py` | none |
| `duration` | `commands/duration/register.py` | none |
| `assemble` | `commands/assemble/assembler.py` | none |
| `generate` | `commands/generate/fal.py` (fal.ai queue REST: submit → poll → download) | none (fal.ai is already cloud) |
| `lipsync` | `commands/lipsync/sadtalker.py` (SadTalker `inference.py` subprocess in an isolated venv) | none (runs offline, local GPU/CPU) |
| `modal-diagnose` | `commands/modal_diagnose/register.py` | `run_diagnose`, `run_file_roundtrip`, and `run_media_pipeline` |

`video pipeline` always generates ASS subtitles and does not expose the granular transcription command's `--use-groq` flag. Publishing integrations should invoke the granular commands when they need independent retry or resume boundaries.

## Dependencies and Integration

### External and system dependencies

- `click` and the shared `common` package provide the CLI and command-discovery integration.
- `auto-click-auto` is currently declared in `pyproject.toml` but is not imported by this package.
- `numpy` provides RMS analysis and image-array operations.
- `moviepy` provides local silence removal, concatenation, and assembly.
- `faster-whisper` provides local transcription.
- `requests` supports the Groq transcription request and the fal.ai queue/storage REST calls.
- `modal` provides remote execution and the Modal image.
- `Pillow` is used by `commands/assemble/assembler.py` and `commands/slideshow/builder.py` and is declared in `pyproject.toml`.
- `python-dotenv` is an optional import used for repository `.env` loading but is not currently declared directly in `pyproject.toml`.
- `ffmpeg` and `ffprobe` must be installed on the host for local operations.
- The Modal image installs ffmpeg and media Python packages separately in `modal_client/app.py`.

### Repository integrations

- Imports shared CLI and registry code through `common/cli/base.py` and `common/core/registry.py`.
- Is invoked as a subprocess by `webux-cli/webux/short_publish/pipeline.py`, `webux-cli/webux/long_publish/pipeline.py`, and `webux-cli/webux/storyboard/pipeline.py`.
- `webux-cli/webux/short_publish/utils.py` uses `video duration` for progress calculations.
- The design and resume boundaries are recorded in `_doc/adr/010-modal-remote-processing.md`.

## Do's

- Return a `CommandManifest` from every `commands/*/register.py` module.
- Keep command implementations in the command package and shared cross-command behavior in `commands/remote.py` or `modal_client/`.
- Preserve stdout and stderr contracts when adding status output or new commands.
- Validate input paths, timestamps, output requirements, and remote credentials at the command boundary.
- Test both the local and Modal paths when changing a remote-capable operation.
- Use `spawn_and_get` for granular remote calls so SIGINT and SIGTERM can cancel an active Modal function.
- Update `README.md` and this file in the same change as any user-facing command or architecture change.

## Don'ts

- Do not rename `modal_client` to `modal`; the current name avoids shadowing the installed `modal` package.
- Do not mount or import repository code implicitly from a Modal worker; worker helpers must remain serializable and self-contained.
- Do not change one side of a local/remote media algorithm without reviewing and updating the corresponding worker helper.
- Do not use `video pipeline` in a caller that needs independent stage retry or resume behavior.
- Do not describe `cut` as frame-accurate; it uses ffmpeg stream copy.
- Do not claim that the shared `--verbose` flag changes video logging; `cli/main.py` currently configures logging at `CRITICAL`.
- Do not claim that `assemble --zoom-from` or `--zoom-to` overrides a supported motion profile; supported profiles currently define their own motion values.
- Do not swallow media, subprocess, credential, or serialization errors without converting them into an actionable CLI error.
- Do not assume an explicit output parent directory exists (exception: `generate -o` creates missing parents per user requirement).

## Pitfalls

- **Modal package shadowing:** `modal_client` is deliberately distinct from the third-party `modal` package. A rename can make imports resolve to the wrong module.
- **Remote drift:** `modal_client/remote_steps.py` duplicates local silence removal, transcription, subtitle burn-in, and concatenation logic. There is no automated parity check, so review both implementations for every behavior change.
- **Root `.env` and path timing:** `cli/main.py` loads the repository `.env` and changes the working directory to the repository root before Modal imports and Click parses arguments. Modal's `Secret.from_dotenv()` also depends on that root file; running from another directory without this setup can produce an empty remote secret, and relative file arguments are resolved from the repository root.
- **Packaging omissions:** `pyproject.toml` uses an explicit package list that currently omits newer command packages and `common`. The documented editable checkout install can work while a clean wheel install is incomplete; do not assume packaging parity without a build-and-install check.
- **fal quota auto-selection is ordered fallback, not a quota query:** fal.ai exposes no "remaining free generations" counter, so `generate --model auto` tries the catalog in order and skips models that fail with quota/billing errors. Always echo the model used to stderr.
- **fal queue URLs come from the submit response:** the gateway canonicalizes the app route (e.g. `minimax/h3-max/text-to-video` is served as `fal-ai/minimax`), so `submit()` returns `status_url`/`response_url` and polling must use those — hand-built `{endpoint}/requests/{id}/...` paths return HTTP 405.
- **fal endpoint IDs drift:** the catalog changes often; `--list-models`/`--refresh-models` re-discovers via `GET api.fal.ai/v1/models`. Keep the curated `MODEL_CATALOG` to verified IDs and accept full endpoint IDs verbatim.
- **fal has no free-quota API:** the Platform Models API exposes no pricing/free-quota fields, and sandbox-free (5/day) is playground-only while API calls are pay-per-use. `sandbox_free` on `FalModel` is curation for `--list-models --free-only`, not a billing exemption.
- **fal payload schemas differ per model:** unknown keys are rejected server-side, so send only the minimal cross-model payload and expose model-specific keys via `--set KEY=VALUE`.
- **lipsync needs a CUDA torch, not the system one:** system Python ships CPU-only torch; `video lipsync --setup` installs CUDA PyTorch into an isolated venv under `~/.local/share/fast-market/video/sadtalker` and never touches system packages.
- **lipsync VRAM budget:** `--size 256` without enhancer fits ~4GB; `--size 512` or `gfpgan` can exceed 8GB. Default to the light path and escalate explicitly.
- **lipsync venv-local basicsr patch:** basicsr 1.4.2 imports `torchvision.transforms.functional_tensor` (removed in tv>=0.15); `setup()` auto-patches the venv copy with a try/except fallback. Re-apply is idempotent.
- **Missing output parents:** Most commands write directly to the resolved output path and do not create its parent directory.
- **Silence failure modes:** A file with no usable audio raises `SilentVideoError`. The local implementation removes and rejects a result that is not shorter than the source; the current Modal worker returns the resulting video without that additional check.
- **Simple vs rhythm logging:** Plain `remove-silence` logs `Silence params (threshold=...dB min_silence=...ms) [source]`; `--use-transcript` and `--show-config` log the full `Rhythm params (...)`. The Video Lab parses the latter to pre-fill its UI, so keep the `threshold=<n>dB ... min_silence=<n>ms` substring intact wherever that line is printed.
- **Threshold aggressiveness:** the threshold is RMS in dBFS; a less negative value (e.g. `-35`) marks quiet phonemes as silence and can clip word endings, while `-55` is gentle. `min_silence_duration` is split evenly on both sides of each cut, so raising it also leaves more guard audio next to speech.
- **Transcript-aware silence removal is local-only by design:** `--use-transcript`/`--dry-run` (and `extract-transcript -f json` or any multi-format `-f a,b`) never reach Modal; combining them with `--modal` fails with a clear error. Keep new pause logic in `commands/remove_silence/transcript.py` (no media imports) so it stays unit-testable.
- **Chrome WebM has no container duration:** MediaRecorder writes `Duration: N/A`. MoviePy's `ffmpeg -i` parser raises `OSError` on that header. `commands/media_open.py` (and the Modal copy `_open_video_clip`) takes the duration from packet timestamps. Do not open those files with a bare `VideoFileClip`.
- **Stream-copy cuts:** `cut` avoids re-encoding, so keyframes and timestamps can make an arbitrary cut point imprecise.
- **`concat --copy` assumes identical media:** the ffmpeg concat demuxer decodes no stream, so every input must share codec, resolution and container. It works for audio-only files too, and `--copy --modal` is rejected because the Modal path re-encodes.
- **`podcast`/`extract-audio` are local-only, audio-only and same-format per run:** a video input (e.g. an OBS recording) is accepted and only its audio stream is used — `concat_audio` passes `-vn` so a multi-clip merge produces an audio-only intermediate (a single input is read directly). Inputs are stream-copied before trimming, so one run cannot mix mp3 with wav (the CLI fails with a clear error); different runs may use different formats. `commands/audio_tools.py` holds the shared `concat_audio` / `remove_silence_audio` / `prepare_audio` pipeline; `podcast` renders the background after it, `extract-audio` encodes OGG/Vorbis (`libvorbis -q:a 5`, `.ogg` only) after it. Silence removal reuses `detect_silence_segments_simple` + `plan_kept_ranges`; a fully silent input raises `SilentVideoError`. A video input whose silences are all short is never byte-copied into the trimmed WAV (that would carry its video stream); it is written as audio instead. The podcast background is always re-encoded to H.264/AAC at its native resolution and looped with `-stream_loop -1 -shortest`, and temporary files live in a `.podcast-*` (or `.extract-audio-*`) folder next to the output that is removed in a `finally`.
- **`burn-subtitles` placement is not a `force_style`:** this ffmpeg/libass build (8.0.1, libass 0.17.4) does not interpret the `force_style` `Alignment` field like the ASS style field (`force_style` 10 renders middle-center, 5 renders top-left) and mirrors inline `{\anN}` overrides, so `--position` rewrites the `Alignment` field of the ASS style line on a temporary copy instead. The style value 10 written by `extract-transcript` renders top-left, so the default `--position middle` (5) is what reproduces the historical middle-centered burn. Keep `POSITIONS` and `DEFAULT_POSITION` in `commands/burn_subtitles/register.py` and the copy in `modal_client/remote_steps.py` in sync.
- **`slideshow` is the image+voice ad builder:** `commands/slideshow` accepts images + optional `--audio`, `--aspect 16:9|9:16` (1920×1080 / 1080×1920), `--fit resize|crop|pad` (default resize = stretch; crop = cover+centre; pad = black bands) and optional per-image `--durations` (one value repeats). Equal split by default; explicit durations that do not sum to the audio length extend the last image or trim the tail. Each fitted slide is pre-rendered to a temp PNG with the shared overlay (`common/media/text_overlay.py`, also used by image-cli), then ffmpeg concat-demuxer + AAC encodes it (`-shortest`) in a temp folder beside the output. Overlay defaults match YT Thumbnail (youtube publish `thumbnail_overlay_*`, then image `overlay` config). The command is always local; `common/media` must be present for both video-cli and image-cli.
- **`short-extractor` always outputs 9:16:** `--layout stack` crops the left/right edges and stacks them vertically, keeping the full frame; `--layout crop` zooms and center-crops, so it discards everything outside the 9:16 window; `--layout fit-blur` keeps the full frame centered over a blurred copy of itself on a fixed 1080x1920 canvas. `--zoom`/`--center-x`/`--center-y` are rejected outside `crop`, and `--fg-zoom`/`--bg-blur`/`--bg-brightness` outside `fit-blur`.
- **`fit-blur` is the only ffmpeg-backed layout:** MoviePy 2 has no Gaussian-blur effect, so the background blur, dimming, and compositing run through an ffmpeg `filter_complex` graph. Keep its option ranges (`--bg-blur` 0–1024, `--bg-brightness` in `(0, 2]`) in sync with what the `gblur` and `colorchannelmixer` filters accept. `--bg-brightness` is multiplicative (1.0 = unchanged), and the foreground is centered, so it is cut equally at both edges.
- **`short-extractor --segments` naming and stdout:** outputs are named after the sanitized segment title, or `<input stem>_short_<n>` where `n` counts only the untitled segments in file order (so titles present in the list shift later numbers). Existing files are never overwritten — a ` (2)` suffix is added. One output path per input segment is printed to stdout, so the MoviePy write call uses `logger=None` to keep its progress output off stdout.
- **`short-extractor` crop anchors are edge-based:** `--center-x 0`/`--center-y 0` anchor the zoom window at the left/top edge (the source plugin's behavior), and `1` moves it only halfway across the available slack. Output dimensions are rounded down to even numbers so the H.264 encode does not fall back to a 4:4:4 pixel format. `--layout crop` fails on sources narrower than 9:16, and `--layout stack` warns when the source is already portrait because it doubles the height.
- **VFR slow-motion trap:** a stream-copy cut of a VFR file (e.g. OBS/Chrome VP9, static talking head) gets a computed average fps far below the container rate. MoviePy would adopt that average, misindex frames (`int(fps*t)`), and re-encode in slow motion with normal-speed audio. `commands/media_open.open_video_clip` (and the Modal `_open_video_clip` mirror) forces the container rate when average and container differ by >5% — the same rate files with undetermined average already get. CFR files are untouched.
- **Assembly zoom options:** Supported named and dynamic motion profiles currently ignore the CLI zoom fallback values.
- **Model availability:** The Modal image preloads the `medium` Whisper model. Other requested model sizes may need runtime download or may fail in a restricted worker environment.
- **Pipeline feature asymmetry:** `extract-transcript --use-groq` is not a `video pipeline` option; do not infer that the combined command accepts every granular option.
- **Modal transcript format asymmetry:** Modal Groq transcription is used for ASS output only; SRT and TXT requests use the worker's `faster-whisper` path.

## Tests

Run the package tests from the repository root:

```bash
pytest video-cli/tests/ -v
```

Or run them from `video-cli/`:

```bash
cd video-cli
pytest tests/
```

The suite covers:

- Timestamp parsing, `head`/`tail` selection, and stream-copy failure handling in `tests/test_cut.py`.
- Subtitle placement (`--position` style rewrite and rendered glyph position) in `tests/test_burn_subtitles_position.py` (requires `ffmpeg` and `ffprobe`).
- 9:16 stack/crop/fit-blur geometry, segment JSON parsing and naming, range validation, end clamping, and CLI option validation in `tests/test_short_extractor.py` (requires `ffmpeg` and `ffprobe`).
- `ffprobe` duration success and failure handling in `tests/test_duration.py`.
- `concat --copy` list construction, ordering, quote escaping, cleanup, and Modal rejection in `tests/test_concat_copy.py`.
- Podcast silence removal, background looping, same-format validation, video-input handling, and temp cleanup in `tests/test_podcast.py` (requires `ffmpeg` and `ffprobe`).
- OGG extraction, video-track dropping, default naming, silence trimming, format/output validation and temp cleanup in `tests/test_extract_audio.py` (requires `ffmpeg` and `ffprobe`).
- fal.ai generate resolution, quota fallback, payload building, and output handling in `tests/test_generate_fal.py` (network-free via monkeypatched client).
- SadTalker command construction, output discovery, and setup helpers in `tests/test_lipsync.py` (no GPU/network; subprocess mocked).
- ASS generation, silence removal, and subtitle-burn regressions in `tests/test_publish_regression.py`.
- Transcript-aware pause classification, kept-duration math, keep-segment building, transcript loading, and JSON transcript output in `tests/test_remove_silence_transcript.py` (media-free except the marked integration cases).

The publish tests require the direct media dependencies (`moviepy` and `faster-whisper`) and fail with `ModuleNotFoundError` when those packages are unavailable; they are not conditionally skipped for missing packages. Golden fixtures can be regenerated with `pytest video-cli/tests/test_publish_regression.py --generate-golden`; regeneration overwrites fixtures and may invoke a real model, so use it only for intentional behavior changes.

## Observability

- Command status messages use `click.echo(..., err=True)` and are intended for stderr.
- Final output paths are printed to stdout by file-producing commands.
- `video duration` prints only the three-decimal numeric result.
- `video assemble --format json` prints one JSON object for scripting.
- `video generate` echoes `Using model: <endpoint> (<mode>)` to stderr and prints the output path (`text`) or a JSON object (`--format json`) to stdout.
- `video modal-diagnose` reports the remote Python, ffmpeg, faster-whisper, and MoviePy environment.
- `video modal-diagnose --full` additionally verifies an ffmpeg byte round trip and a tiny-model media pipeline; it creates local temporary output files and uses remote resources.
- The root `--verbose/-v` option is inherited from `common.cli.base`, but video currently configures logging at `CRITICAL`; use the explicit status messages and diagnostic command for troubleshooting.

## Extension Points

### Add a local command

1. Create `commands/your_command/` with `__init__.py` and `register.py`.
2. Define a Click command whose arguments and options represent the file-level contract.
3. Return `CommandManifest(name=..., click_command=...)` from `register(plugin_manifests)`.
4. Add local tests for successful and failure paths, then update `README.md` and this file.

`common.core.registry.discover_commands` finds the new registration automatically.

### Add a remote-capable operation

1. Implement the worker-side function in `modal_client/remote_steps.py` with byte-oriented inputs and outputs.
2. Add the local bridge in `commands/remote.py` and the `--modal/--local` option to the command.
3. Preserve the same output path, format, error, and stdout/stderr contract as local mode.
4. Test serialization, remote failure handling, and local/remote parity.
5. Update ADR 010 when a transport, cancellation, or resume boundary changes.

### Add a new motion profile

1. Add its normalized zoom and anchor tuple to `_PROFILES` or the appropriate dynamic-motion list in `commands/assemble/assembler.py`.
2. Keep the profile name in the Click choices generated from `MOTION_CHOICES`.
3. Verify the output remains 1280×720 and that the profile does not require changes to the documented zoom fallback behavior.

## Related Documentation

- See [`README.md`](README.md) for installation, configuration, examples, and the CLI reference.
- See [`../_doc/adr/010-modal-remote-processing.md`](../_doc/adr/010-modal-remote-processing.md) for Modal transport, cancellation, and resume decisions.
- See [`../common/core/registry.py`](../common/core/registry.py) for command discovery.
- See [`../common/cli/base.py`](../common/cli/base.py) for shared global options.
- See [`../.doc/GOLDEN_RULES.md`](../.doc/GOLDEN_RULES.md) for repository documentation and change rules.
