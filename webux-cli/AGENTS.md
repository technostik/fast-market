# webux-cli

## 🎯 Purpose
Modular web UI server for fast-market: a single `webux serve` process hosts multiple plugin tabs, each contributing one FastAPI router and one UI page.

## 🏗️ Essential Components
- `webux_entry/__init__.py` — package entry point, exports `main`
- `cli/main.py` — CLI bootstrap: discovers plugins and commands via `common.core.registry`
- `core/server.py` — FastAPI app factory: lazy-mounts plugin routers, injects shared nav into every plugin page
- `core/security.py` — `_assert_path_safe(path, roots)` path containment guard (HTTP 403 on violation)
- `commands/serve/register.py` — `webux serve` (uvicorn, --host, --port, --open, --restart)
- `commands/setup/register.py` — `webux setup show | reset | show-path`
- `webux/fileviewer/` — **Files** tab: browse/edit config, data, workdir files with CodeMirror
- `webux/soundlab/` — **Sound Lab** tab: quick TTS engine test bench (engine picker, per-engine params, FR/EN preset phrases or free text, audio preview), SadTalker talking-head lipsync (face image upload, `video lipsync` run, video preview) and a debug log console
- `webux/video_lab/` — **Video Lab** tab (More): pick one source video or audio with preview, tick remove silence / ASS / TXT / JSON subtitles / Modal, choose local Whisper or Groq `whisper-large-v3`, then run the ticked `video` CLI calls independently (no pipeline, no queue) and show the outputs + meta log. Also merge clips (stream copy, video or audio), extract the audio track of audio/video files to OGG after silence removal (`video extract-audio`), and build video podcasts (audio or video treated as audio + silence removal + a looped background from a shared configurable folder)
- `webux/yt_poster/` — **YT Poster** tab: batch-post YouTube comments/videos, regenerate replies
- `webux/skill_runner/` — **Plan Editor** tab: load `*.run.yaml` plans, edit skill/prompt files

## 📋 Core Responsibilities
- Serve a unified dark-themed web UI at `http://host:port/`
- Mount each plugin's FastAPI router under `/api/{plugin_name}/`
- Serve each plugin's page at `/{plugin_name}` with shared nav injected automatically
- Lazy-mount routers: defer `app.include_router()` until the first request to `/{name}` or `/api/{name}/...`
- Expose `POST /api/system/exit` for in-browser server shutdown

## 🔗 Dependencies & Integration
- Imports from: `common.webux.base` (`WebuxPluginManifest`), `common.webux.registry` (`discover_webux_plugins`), `common.core.registry`, `common.core.config`, `common.structlog`
- Plugins registered via `pyproject.toml` entry group `fast_market.webux_plugins`
- `yt_poster` calls `youtube batch-comment-post/batch-video-post` and `prompt batch-apply` via subprocess
- `yt_poster` calls `toolsetup workdir prev/last` for workdir navigation
- External deps: `fastapi`, `uvicorn`, `psutil` (port kill on `--restart`), `pyyaml`, `requests` (skill_runner URL load)

## 📦 WebuxPluginManifest Contract
Each `register(config: dict) -> WebuxPluginManifest` must provide:

| Field | Description |
|-------|-------------|
| `name` | Unique slug — tab id, URL path, API prefix |
| `tab_label` | Visible tab label |
| `tab_icon` | Emoji shown in nav |
| `api_router` | `APIRouter` mounted at `/api/{name}/` |
| `frontend_html` | Full HTML page (server injects nav CSS + JS + `<nav>` automatically) |
| `order` | Integer for tab ordering (lower = leftmost) |
| `lazy` | `True` by default — defers router mount to first request |
| `group` | Toolbar dropdown group (e.g. `"Publish"`); empty = hub fallback mapping, then `"More"` |
| `busy_check` | Optional `Callable[[], bool]` — True while a long operation runs. Aggregated by `GET /api/system/busy`; the hub disables the profile switcher while any plugin is busy. Must be cheap and side-effect free (never call a status helper that auto-starts work). |

Tabs are bucketed into toolbar dropdowns (Workspace 📁, Publish 📤, Create 🎨,
Observe 👁, More 🧩) in `core/server.py` (`_WEBUX_GROUP_ORDER`,
`_WEBUX_GROUP_ICONS`, `_WEBUX_GROUP_FALLBACK`). The manifest `group` wins;
`_WEBUX_GROUP_FALLBACK` covers pre-group plugins; unknown plugins land in
"More". Custom group names render after the built-ins with a 🧩 icon.

## 🌐 API Conventions
- Plugin APIs: `/api/{plugin_name}/...`
- Plugin UI pages: `/{plugin_name}`
- Root `/` redirects to first discovered plugin tab
- `/shell` fallback page lists all tabs
- `POST /api/system/exit` → graceful shutdown
- `GET /api/system/busy` → `{"busy": bool, "active": [plugin, ...]}` aggregating every manifest's `busy_check`

## 🔒 Security Rules
- Every filesystem endpoint must call `_assert_path_safe(resolved_path, roots)` before read/write
- Use `Path.resolve()` before the safety check — never pass raw user input
- Reject out-of-root paths with HTTP 403
- Never traverse symlinks in directory trees (`_tree()` skips symlinks)

## ✅ Do's
- Discover plugins via entry points — never hardcode names in `core/server.py`
- Keep `register()` side-effect-free; defer heavy imports into request handlers
- Use `common.structlog` for all logging (structured, grep-friendly)
- Always create a `.bak` backup before overwriting files (both fileviewer and skill_runner do this)
- Fail loudly on malformed plugin registration — do not swallow errors at startup

## ❌ Don'ts
- Don't hardcode plugin names in `core/server.py`
- Don't bypass `_assert_path_safe` for any path-bearing endpoint
- Don't duplicate nav markup in plugin HTML — server injects it
- Don't mount plugin routers outside `/api/{name}/...`

## ⚠️ Pitfalls
- **--restart requires psutil**: `psutil` kills the process on the target port; if not installed the flag silently does nothing. Ensure `psutil` is in the dependencies.
- **lazy mount race**: the ASGI middleware mounts lazily; concurrent requests to an unmounted plugin may 404 on the first hit. Acceptable for single-user CLI use.
- **yt_poster subprocess path**: calls `youtube` and `prompt` CLIs — they must be in `PATH` and configured. Missing CLI → HTTP 500 with the subprocess error in the response.
- **workdir not configured**: `yt_poster` and `fileviewer` return HTTP 404 when `workdir` is absent from `~/.config/fast-market/common/config.yaml`. Run `toolsetup workdir init <path>` first.
- **plugin order**: `order` in `WebuxPluginManifest` controls tab position; lower numbers appear leftmost. Default ordering: fileviewer=30, skill_runner=20, yt_poster=40, soundlab=75.
- **profile switching is locked while anything runs**: the toolbar script polls `/api/system/busy` every 3s and disables `#webux-profile` (and every `[data-profile-lock]` page picker). It re-checks once more on `change` before writing `localStorage`/reloading, so a stale poll cannot let a switch through. `busy_check` probes must be side-effect free — e.g. short_publish reads `pool._pool_state["running"]`, never `get_pool_state()` (which auto-starts the worker).
- **profile colours are deterministic, not stored**: every profile gets a dark tone from `common/webux/theme.py:profile_tones()`. Hues are **evenly spaced over the sorted profile list** (`PROFILE_HUE_OFFSET`, 2 profiles ≈ 180° apart, 3 ≈ 120°…) — a per-name hash gave two profiles near-identical blues. To force a colour, add `profile_colors: {<name>: '#rrggbb'}` to the webux tool config; the CLI writes it to the `_shared` profile so the map applies whatever the active profile is: `webux setup profile-color set <profile> '#7c3aed'` (also `show` / `clear` / `tone`). The hub emits `[data-profile="<name>"]` rules and a `window.WEBUX_PROFILE_TONES` map on each page; `.webux-nav` uses `var(--profile-bg)`, and long_publish/short_publish tint `.wrap.profile-surface` via `window.webuxApplyProfileTone(el, name)`. Short_publish pool rows call it per item with `item.profile` (fallback: page profile) so each queued channel keeps its own tone. Publish component tint is scoped to the element: the page `#jobProfile` never overwrites the toolbar's `data-profile`.
- **page profile pickers beat the toolbar**: `short_publish` and `long_publish` each have a `#jobProfile` selector defaulting to `currentProfile()` (toolbar). It drives every profile-scoped call on the page: config GET/POST, `/list-prompts?profile=`, `/list-videos?profile=` (short_publish), start/add-to-pool. Resume/Retry ignore it and use the profile persisted in the meta log so a half-processed video never moves account.
- **short_publish page picker stays usable during a pool run**: `#jobProfile` carries `data-profile-lock data-profile-lock-allow="short_publish"`, so `applyBusy()` computes `blockers = active − allow` and leaves it editable while *short_publish itself* is the busy plugin — the pool queue is sequential, so the next video can be queued for another channel while the current one uploads. It locks again as soon as another plugin is busy (two pipelines would race on the process-wide `FASTMARKET_PROFILE`). The toolbar `#webux-profile` has no allow attribute and always locks; `long_publish`'s picker stays locked too (no queue, `/start` has no guard). `data-profile-lock-allow` never goes on the toolbar select: it is matched by id, not by `data-profile-lock`.
- **short_publish `get_pool_state()` must not write `.publish-pool.json`**: it is a read used by the page poll and by tests that swap the in-memory `_pool`. A save from that path replaced the real pool with a fixture item (`a.mp4`) and dropped every Watch / Studio link. Recover a duration in memory (and in that video's meta log) only.
- **short_publish pool duration is the processed file**: the name chip and the in-progress step tags show the renamed/concatenated clip (`upload_duration_seconds`, measured after step 3, signature included) — never the source-file length (`duration_seconds`). Source length belongs on the file picker only. A finished row shows that same length just after "Edit in Studio", as `xx min yy s`, with a green check when it is at most 3:00 and a warning when it is over (upload is blocked in that case). A stored `0` is a failed probe, not a length: ffmpeg 8 rejects `format/duration` and `noprint_wrappers:1`, so `_get_video_duration` must use `format=duration` and `noprint_wrappers=1:nokey=1`, and `get_pool_state()` re-probes `files.final_video` when the stored value is missing or 0. Do not upload when the probe fails.
- **short_publish pool rows keep their add-time profile**: the YouTube account is chosen when "Add to pool" is clicked and stored on the pool item (and in the meta log). `get_pool_state()` must expose `profile` for every item so the pool's "Edit in Studio" link can show it on hover; old entries fall back to the meta log, then the active profile.
- **short_publish processing options travel with the pool item**: `do_remove_silence`, `do_burn_subtitles`, `subtitle_position` and `use_modal` are chosen in the run form and must be stored on `PoolItem` (+ `.publish-pool.json`, defaulting to `True` / `"middle"` for legacy entries), forwarded by the pool worker to `_create_publish_job(...)`, and read from there by the pipeline. They used to be dropped by `POST /pool/add` and hardcoded to `True` in `_create_publish_job`, so a queued video always ran remove-silence + burn-subtitles + Modal whatever the boxes said. `get_pool_state()` exposes them so the row can show the non-defaults (`🔇✖` / `💬✖` / `💬↓` / `💻`), and `_save_meta` records them. Resume / redo-post-publish / re-upload jobs set `record_processing_options=False` — they force some of those flags off and must not overwrite what the original run recorded. `subtitle_position` mirrors `video burn-subtitles --position` (`middle|bottom|top|top-left`, default `middle`): `models.normalize_subtitle_position()` validates it at the API boundary (HTTP 400 on garbage) and the pipeline passes it explicitly, so the web UI never depends on the CLI default. The run form select (`#subtitlePosition`) is deliberately **not** persisted in `localStorage` and is reset by `onFileSelected()`: every newly proposed video must start at the historical middle placement.
- **short_publish re-upload reuses steps 0-3**: `POST /reupload` starts at step 4 with a *target* profile and the meta's `files.final_video`, title, description and transcript. It resets `pinned_comment_id` (otherwise the target channel would never get a comment), re-applies the target profile's description signature (from `description_raw`; legacy metas strip the old profile's signature suffix), appends every publish to `uploads[]`, and updates the matching pool row via `set_item_upload_result`. The old upload is never deleted (no YouTube delete CLI) — the dialog links to Studio for manual cleanup. `_run_pipeline_core` only requires the original source for `from_step < 4`, so re-upload survives an archived source; `Clear finished` moves the final video and deletes the meta, making re-upload impossible afterwards.
- **short_publish pool retry is structured**: `POST /pool/retry-item` returns `{ok, error?, from_step?}` from `pool.retry_item()` — never a bare bool, so the UI can explain a no-op (item gone, source deleted, row not failed). `retry_item()` matches a row by resolved path, raw path, then basename (same fallback as `remove_from_pool`, and it heals a legacy relative source), and writes `retry_count`/`retry_from_step` to `.publish-pool.json` (previously memory-only). `start_pool()` re-creates `_worker_task` when it is `None` or `done()` even if `running` is still True, otherwise a queued retry would never be drained.
- **Video Lab's silence overrides must reach the job**: `POST /start` copies `silence_threshold` / `silence_min_duration` onto `LabJob`; without that the step label shows the UI values while `_run_job_core` silently runs the config-file values (a `-50 dB` request actually ran at the shared config's `-35 dB`, discarding quiet word endings). The simple CLI path logs `Silence params (...)`, while `--show-config` and transcript/rhythm mode keep the full `Rhythm params (...)` line that `_RHYTHM_LINE_RE` parses.
- **`_run_step` streams raw chunks**: ffmpeg/MoviePy progress is `\r`-terminated with no `\n`, so `StreamReader.readline()` buffers the whole run and raises `ValueError: Separator is not found, and chunk exceed the limit` at asyncio's 64 KiB limit. Split on `[\r\n]` from `stream.read()` and keep the output bounded. The same applies to `short_publish/utils.py:_run` and `long_publish/utils.py:_run`, which stream `video remove-silence` for publish jobs.
- **Video Lab shares short_publish's meta log**: `webux/video_lab` writes the same `<stem>-meta.json` and reuses `short_publish.models.STEP_NAMES` / `_INTERMEDIATE_RE` / `is_no_signature_source` so a lab pass is resumable in the publish tab. `_write_meta` must always merge into the existing JSON (title, description, uploads, `do_burn_subtitles`, `subtitle_position` are short_publish's) and only Video Lab's own run history lives under `video_lab.runs`. Silence = step 0, ASS = step 1; TXT-only and JSON-only runs are deliberately **not** marked as step 1 because short_publish's resume would then skip transcription and later fail without an ASS file. ASS also writes `<stem>_transcript.txt`; a standalone TXT run writes the same canonical sidecar, and a multi-format run's `<stem>.txt` is renamed to it. The transcript engine is `local` or `groq` (appends `--use-groq`, fixed `whisper-large-v3`, needs `GROQ_API_KEY`). JSON and multi-format transcription are local-only in the video CLI, and Modal's Groq path is ASS-only, so `--modal` is dropped (and reported in the step output) for every Groq run that is not ASS-only. One lab job at a time; `/start` returns 409 while `_is_busy()`.
- **Video Lab command jobs never write the meta log**: `POST /merge` (stream copy via `video concat --copy`), `POST /podcast` (merge + silence removal + looped background via `video podcast`) and `POST /extract-audio` (the same chain, encoded to OGG via `video extract-audio`) run as `LabJob(kind="merge"|"podcast"|"audio")` in the same `_jobs`/`/status` machinery, so they share the 409 busy guard and the toolbar profile lock. `_run_command_job` deliberately skips `_write_meta`: all outputs are brand-new publishable sources, and a meta log would mark `do_remove_silence` on a file short_publish has never processed and hide the output from the file lists. `GET /list-files?all=1` (the “All files” checkbox next to the reload button, persisted with the UI state) bypasses the intermediate/produced filters so an already-processed output (e.g. `*_nosilence.mp4`) can be reused as a merge or podcast source; it still lists media extensions only. Podcast and extract-audio accept **video files** and use them as their audio track (the video stream is ignored); merge still refuses a mixed audio/video run. `_validate_clip_list` no longer takes an `expect=` kind argument — the same-suffix rule already implies one kind per run. Output names are stems (the server appends the first clip's suffix for merge, `.mp4` for podcast, `.ogg` for extract-audio) and collisions get ` (2)`, ` (3)`; the audio job's output is exposed as `files.audio` and its default stem is `<first>_audio`.
- **Video Lab's background folder is a `_shared` setting**: the Config expander reads `video_lab.background_path` from `load_tool_config("webux")` (default `~/Vidéos/Background`) but `POST /config` writes only that key to `profiles/_shared/webux/config.yaml`, directly (same pattern as `webux setup profile-color`), so profile themes and per-profile settings are untouched. `GET /list-backgrounds` lists only video extensions inside that root and skips symlinks that escape it; `/preview?scope=background` is checked against the background root instead of the source root. Audio listings are no longer Ogg-only: the lab lists `ogg,mp3,wav,m4a,flac,aac,opus` because merge and podcast accept them.
- **long_publish video extensions are shared**: `youtube.publish.video_extensions` is the same key short_publish reads. The long-publish default is `mp4,mkv,webm`. A stored value that is exactly the legacy `mp4,mkv` (any order or spacing) is rewritten to that default on `GET /config`. Any other saved list, including one that drops `webm` on purpose, is left unchanged.
- **long_publish Retry uses the meta log**: `*-long-meta.json` records `completed_steps`. Retry starts at the first index missing from `completed_steps` and `skipped_steps`. The thumbnail engine select on that run overrides `youtube.publish.thumbnail_engine`; an empty select still follows the image CLI default (`flux2cloud` on this profile).
- **long_publish hides a source only once uploaded**: the video list skips a source when every step is done-or-skipped AND the upload step completed. A run that skipped the tail (no thumbnail/signature/upload) stays selectable with retry available.
- **long_publish suggests thumbnails, YT Thumbnail edits them**: the pipeline only keeps the "Generate thumbnail" checkbox. Step 3 resolves the scene from `youtube.publish.default_thumbnail_prompt` (fallback `youtube-thumbnail`) and the overlay title from `default_thumbnail_overlay_prompt` (fallback `youtube-thumbnail-title`), writes both into `*-long-meta.json` (`thumbnail_prompt` / `thumbnail_overlay_title`) **before** calling `image generate`, and prints "🎬 Suggested scene" / "🔤 Suggested overlay title" in the step output. The scene prompt is applied with `guideline=` empty (the template declares `{guideline}`, filled by the YT Thumbnail tab when the user typed a brief). There is no regenerate/re-upload sub-form any more: `/regenerate-thumbnail`, `/push-thumbnail`, `/replace-base-image` and `/list-thumbnails` are gone — published-video thumbnails are edited in the YT Thumbnail tab, which reads those two meta keys as its starting point.
- **transcripts are discovered, never duplicated**: `common/webux/transcripts.py:find_transcript()` is the only lookup (meta `transcript_txt` → meta ASS converted to text → `<stem>_transcript.txt` / `<stem>.transcript.txt` sidecars → meta `transcript_text`); placeholders `(transcript unavailable)` / `(no transcript…` are ignored. The pipeline seeds the job from the previous `*-long-meta.json`, so long_publish step 1 reuses a hit (`♻ Reused existing transcript`) instead of paying for Whisper, and `/review-info` uses the same helper so the Quick prompt box works before a run. yt_thumbnail's suggestions use it too, so a transcript produced by either tab is picked up by the other. Rhythm mode still regenerates the word-level JSON it needs for the cut.
- **long_publish rhythm mode is opt-in and local-only**: `rhythm_silence` (frontend "Silences" select → "🎵 Rhythm") inverts steps 0/1 — word-level JSON transcript first, then `video remove-silence --use-transcript`, then normalize of the cut. The select has 3 states (remove/rhythm/keep, default remove); the API still receives the `do_remove_silence`/`rhythm_silence` booleans. Old order untouched when off, rejected with HTTP 400 together with `use_modal`/`transcript_mode: none`/disabled silence removal, and recorded in the meta log. Step indices never change; only the per-job display names do.
- **long_publish manual mode (forced title)**: a non-empty `title_override` on `/start` or `/resume` (UI field "Title") turns the run manual — step 1 (Whisper) and the thumbnail step are skipped, and step 2 calls no LLM at all: the title is the field and the description is `description_prefix` + sources + `description_override` + signature. A non-empty `description_override` alone only replaces the summary LLM call. Overrides are persisted in `*-long-meta.json` and reused by Retry/Resume, the title is validated against YouTube's 100-char limit (HTTP 400), rhythm mode is rejected together with it (step 1 would be needed for the cut), and the frontend unchecks/disables the thumbnail controls plus the 🎵 Rhythm option while the field is non-empty. Thumbnails for such a run are built in the YT Thumbnail tab.
- **long_publish rhythm tuning lives in the publish config**: `rhythm_*` keys (tolerance, paragraph threshold, 4 pause targets, crossfade) are edited in the Config panel and passed as CLI flags to the rhythm cut. Empty = unset → the video config file / code default applies. `cut_time` (per-run, `MM:SS` or seconds, same as short_publish) trims the tail via `video cut` before anything else; it is one-time (cleared after use) and `*_cut.mp4` files are hidden from the source list like other intermediates.
- **publish → corpus is best effort and lives in one helper**: the "Add to corpus" checkbox (`#doAddCorpus` long, `#addToCorpus` short) is checked by default; it also exists on short "Add to pool" but **not** in the re-upload dialog, which inherits `do_add_to_corpus` from the meta log. Both pipelines call `webux/video_corpus.py:maybe_add_to_corpus` right after a successful upload when `do_add_to_corpus` is on, the upload was not skipped, a `video_id` exists and the video was not already indexed (`corpus_video_id`). It runs `corpus add --source youtube ...` directly (no YouTube API, no quota) and writes the description to corpus metadata only — it is not searchable. No transcript / placeholder (`(transcript unavailable)`, `(no transcript…`) / empty title → skip and append a `⚠ Corpus add failed (non-blocking)` warning to the upload step. Any corpus failure, timeout (900s) or missing `corpus` binary must stay warn-only: never let it fail the publish. The result is appended to the upload step output and indexed via `corpus_video_id`/`corpus_handle` in `*-meta.json` for resume/retry idempotency; there is deliberately **no new `STEP_NAMES` entry** (it would shift resume/retry indices).
- **telegram publish alerts are a warn-only shell-out**: short and long publish share `telegram_alert_target` (a named target from the profile's `message/config.yaml`, picked in the Config panel from `GET /telegram-targets`; the ↻ Discover button POSTs `/telegram-targets/discover`, which shells out to `message targets discover --format json`). Each page has its own seed key (`short_telegram_alert_enabled` / `long_telegram_alert_enabled`) and the run-form checkbox is tri-state in the job (`do_telegram_alert=None` follows config; resume/retry force `None`). The alert text is per profile too: `short_telegram_alert_template` / `long_telegram_alert_template` (Config panel textarea, empty = the historical default). `common/webux/telegram_targets.py:render_alert()` substitutes `{title}`, `{url}` and `{video_id}` **literally** (never `str.format`, so a stray brace in a user message cannot crash a publish), HTML-escapes the title/URL for `parse_mode=HTML` and keeps user markup (`<b>`, `<a href>`). `_maybe_send_telegram_alert` runs after the upload step, once per job (`telegram_alert_sent` in memory), calls `message alert <text> --target <id> --format json` with `_job_env(job)` and a 90s timeout, and appends a warning instead of failing the publish. Never import `python-telegram-bot` from webux: `common/webux/telegram_targets.py` only reads config and uses the CLI subprocess.

## 🧪 Tests
- Test files: `tests/`
- Run with: `pytest tests/ -v` from `webux-cli/`
- Key scenarios: `test_fileviewer_listing.py` (tree/file API), `test_server_lazy.py` (lazy mount), `test_yt_poster.py` (post/load API)

## 🔍 Observability
- Verbose logging: pass `--verbose` via CLI context; default level is `CRITICAL`
- Key log markers: `server_start`, `server_exit_requested`, `webux_plugin_lazy_mounted`, `webux_no_matching_plugin`, `yt_poster_load`, `yt_poster_post_start`, `yt_poster_post_done`, `fileviewer_tree`, `fileviewer_read_file`, `fileviewer_save_file`, `skill_runner_tree`, `skill_runner_read_file`

## 🛠️ Extension Points
- **Add a new tab plugin**:
  1. Create `webux/<name>/` with `__init__.py`, `plugin.py` (FastAPI `APIRouter`), `register.py` (returns `WebuxPluginManifest`)
  2. Add entry point in `pyproject.toml` under `[project.entry-points."fast_market.webux_plugins"]`
  3. Reinstall: `pip install -e .`
  4. Restart `webux serve` — tab appears automatically
- **Add CLI command**: create `commands/<name>/register.py`, implement `register(plugin_manifests) -> CommandManifest`
- **Add API routes to an existing plugin**: add `@router.get/post/put` handlers in `webux/<name>/plugin.py`

## 📚 Related Documentation
- See `README.md` for installation, serve options, and per-tab usage
- See `common/AGENTS.md` for shared infrastructure (structlog, config, webux base classes)
