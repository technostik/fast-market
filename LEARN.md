# Learn Log

## 2026-09-25 — video-cli documentation

- Reused the `sound-cli` and `image-cli` documentation structure while treating the video command implementations and `video --help` output as the source of truth.
- Documented all nine discovered commands, local versus Modal routing, stdout/stderr contracts, integrations, troubleshooting, and extension points.
- Verified the documented command surface with `video --help` and each command's `--help` output.
- Baseline test run: 10 tests passed; 6 media regression tests could not run because `moviepy` and `faster_whisper` are not installed in the current environment.
- Keep future CLI documentation synchronized with the root tool index and verify claims against the current help text before publishing.

## 2026-10-10 — long_publish webm

- The long-publish file list follows `youtube.publish.video_extensions`. Adding `.webm` to the code default does nothing for a profile that still has the saved legacy value `mp4,mkv`.
- Migrate only that exact legacy set (order and spacing ignored). Leave every other saved list alone, including a deliberate `mp4`-only list.
- `GET /config` is the write point. Stub `_migrate_publish_cfg_if_needed` in config tests so they do not rewrite `~/.config/fast-market/profiles/*/youtube/config.yaml`.
- The same `video_extensions` key feeds short_publish. A long-publish migration also changes which files short_publish lists.

## 2026-10-10 — Chrome WebM duration

- Chrome MediaRecorder WebM reports `Duration: N/A`. MoviePy aborts in `ffmpeg_parse_infos` before silence removal starts. The packets still have timestamps.
- Reproduce the header with `ffmpeg -f webm -live 1`. A normal ffmpeg WebM writes a duration and hides the bug.
- Feed MoviePy the shorter of the audio and video packet ends. Patch both `ffmpeg_reader.ffmpeg_parse_infos` and `audio.io.readers.ffmpeg_parse_infos`; the audio reader keeps its own import binding.
- Keep the Modal copy inside `remote_steps.py`. The worker image does not contain the `commands` package.

## 2026-10-10 — long_publish retry

- `completed_steps` in `*-long-meta.json` is the resume log. The next run starts at the first index that is neither completed nor skipped. For this video that is step 3, Generate thumbnail.
- An empty thumbnail engine follows the image CLI default. On this profile that default is `flux2cloud`, so a retry without picking `flux2` hits the same quota.

## 2026-10-28 — thumbnail subtitle and video refresh

- `image overlay` / `image generate` take `--subtitle`. It is a second pass on the same family and style, at two thirds of the title's resolved point size, top-centered, effect `none`. It is skipped when `--title` is empty.
- Long Publish and YT Thumbnail send that flag from their subtitle fields. A blank regenerate/edit field keeps `thumbnail_overlay_subtitle` from the meta; Apply overlay in YT Thumbnail treats a blank field as clearing it.
- The Upload video list is newest-first (`mtime` descending). The 🔄 button reloads it and selects `videos[0]`. The 10s poll keeps the current selection.

## 2026-10-28 — thumbnail overlay defaults

- Blue text on a small green band is the image CLI built-in overlay (`fg: blue`, `bg: light green`, `band_size: 8`). The long-publish config panel had red/black on the `joriel` profile only, and the publish pipeline passed fg/bg but never the band height.
- Thumbnail generation now applies `thumbnail_overlay_fg/bg/effect/band_size/size_pct/offset` even when the panel is closed. Active profile `techno_sophia` stores red, black, band, 33% height. The image `overlay:` group matches, so a bare `image generate --title` does too.
- In Long Publish the source video sits in the Upload box. Thumbnail regenerate still runs with no video; Update YouTube stays disabled until one is selected.

## 2026-10-28 — yt thumbnail engines

- Active profile `techno_sophia` stored `engines.flux2.model_path: black-forest-labs/FLUX.2-12B`. That repo 404s. The local Klein 4B weights are `~/YouTools/flux2-klein-4b` and the Hugging Face snapshot `black-forest-labs/FLUX.2-klein-4B`. `flux2` now prefers those when the configured id is not on disk.
- The same profile had empty `flux29bcloud.account_id` / `api_token`, and no `flux2cloud` block. The interactive shell had `CLOUDFLARE_ACCOUNT_ID`, but `webux serve` did not, so the thumbnail subprocess still failed. Cloud plugins now fall back to those env vars, and the profile file holds the values the server can read.
- A reference image does not change either failure. Both errors happen before the image is posted.
- Thumbnail compose no longer requires a video. The video picker lives in Publish and is checked only on push.

## 2026-10-24 — shell completion startup

- `eval "$(_{CMD}_COMPLETE=bash_source cmd)"` is unsafe to source from an interactive shell. `browser` on PATH is browser-use. On a terminal it prints a welcome text to stdout, and the indented `<<'PY'` example in that text launches Chrome.
- Close stdin, drop stderr, and eval only when the output contains a Click completion marker (`complete -`, `compdef `, `complete --`). Skip paths under `browser-use`.
- A backslash-newline inside `export LD_LIBRARY_PATH=...` keeps the next line's indent as a second argument. Keep that assignment on one line.

## 2026-10-30 — long_publish manual title

- A forced title removes every AI input of the run: no Whisper, no title/summary LLM, no thumbnail. The thumbnail step is dropped because its image prompt is built from the transcript — the YT Thumbnail tab covers that case.
- A description override alone only replaces the summary call; the title prompt still runs, so Whisper stays.
- The rhythm option is disabled in the UI and rejected with HTTP 400 on the API: rhythm mode cuts with the word-level transcript that manual mode never produces.
- `title_override` / `description_override` live in `*-long-meta.json`, so Retry keeps the manual title after the field is cleared.

## 2026-11-16 — burn-subtitles default placement

- `ffmpeg`'s `subtitles=...:force_style='Alignment=N'` does not use the same numbering as the ASS style line: on this build (ffmpeg 8.0.1, libass 0.17.4) `force_style` 10 renders middle-center while style value 10 renders top-left. Never translate one into the other by value.
- The pre-`--position` burn hardcoded `force_style Alignment=10`, so the historical output was middle-centered even though `extract-transcript` writes `Alignment: 10` in the style line. The backward-compatible default is therefore `middle` (style value 5), not `top-left`.
- Measure placement instead of reasoning about it: render the same ASS through both paths, extract the white-glyph bbox with Pillow, and compare. `tests/test_burn_subtitles_position.py::test_default_position_matches_legacy_burn` pins the old path against the current default.

## 2026-11-17 — short_publish subtitle placement

- `subtitle_position` is a fourth per-run processing option, alongside remove-silence / burn-subtitles / Modal: it must ride on the `PoolItem` (`.publish-pool.json`), be forwarded by the pool worker into `_create_publish_job`, and be passed explicitly by the pipeline as `video burn-subtitles --position`. Relying on the CLI default would silently ignore the queued choice.
- Legacy pool files have no `subtitle_position`; they must load as `middle` so a restart does not move already-queued subtitles.
- Validate at the API boundary (`models.normalize_subtitle_position` → HTTP 400), not in the pipeline: an invalid value would otherwise reach ffmpeg inside a background task where nobody sees the error.
- The run-form select is intentionally outside the persisted `localStorage` UI state and is reset in `onFileSelected()`: "middle by default for every new video" is a product rule, not a remembered preference.

## 2026-12-09 — Video Lab merge and podcast

- Lossless merge is the ffmpeg concat demuxer, not MoviePy: a temp list of absolute paths (`'` escaped as `'\''`), `-f concat -safe 0 -i list -c copy`. It works for audio too and costs seconds, but every clip in one run must share codec/container. `video concat --copy` is opt-in; the default stays the re-encoding MoviePy path.
- A podcast is the same chain in one command: concat audio with `-c copy` (all inputs in a run share a format), remove silence with the existing `detect_silence_segments_simple` + `plan_kept_ranges` helpers on a decoded mono PCM buffer, then `-stream_loop -1` the background under the audio with `-shortest`. Re-encode the background to H.264/AAC; do not stream-copy an arbitrary background codec, and drop its audio.
- Do not write `<stem>-meta.json` for merge/podcast outputs: they are new publishable sources, and a marker like step 0/1 would make short_publish's Resume skip work or hide the file from the pickers. Job history is the lab's in-memory `_jobs` only.
- The background folder lives in `profiles/_shared/webux/config.yaml` (`video_lab.background_path`). Read with the layered `load_tool_config("webux")`, write only that one key to the `_shared` file so per-profile themes and publish settings survive. Path-check the folder listing against the background root, not the source root.
- Test async FastAPI jobs (the lab's `/merge`, `/podcast`) with a real uvicorn server, not `TestClient`: `asyncio.create_task` work does not advance between TestClient requests, so the job looks stuck.
