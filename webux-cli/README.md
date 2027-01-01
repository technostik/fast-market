# webux

Modular web UI server for fast-market — one `webux serve` process, multiple plugin tabs.

## Installation

```bash
pip install -e ./webux-cli
```

## First-time setup

Workdir must be configured before using the Files and YT Poster tabs:

```bash
toolsetup workdir init /path/to/your/workdir-root
toolsetup workdir new
```

## CLI Reference

### `webux serve`

Start the web UI server.

```bash
# Default: all interfaces, port 8007
webux serve

# Custom port
webux serve -p 9000

# Open browser automatically on start
webux serve --open

# Kill any existing server on the port, then start
webux serve --restart

# Combined
webux serve -p 8888 --open --restart
```

**Options:**

| Option | Default | Description |
|--------|---------|-------------|
| `--host` | `0.0.0.0` | Bind address |
| `-p`, `--port` | `8007` | Port |
| `--open` | off | Open browser after start |
| `--restart` | off | Kill existing process on port before starting (requires `psutil`) |

### `webux setup`

Manage webux configuration.

```bash
# Show current config as YAML
webux setup show

# Show config file path
webux setup show-path

# Reset config to empty (backs up existing config)
webux setup reset
```

#### Per-profile colours (multi-profile management)

Every profile gets its own dark background tone, used by the toolbar, the
publish components and each short-publish pipeline row. Tones are assigned by
**evenly spaced hues** over the sorted profile list (two profiles ≈ 180°
apart), so they stay strongly contrasted. To force a colour:

```bash
# Preview the auto-assigned tone for every profile
webux setup profile-color tone

# Force a profile's background (written to the _shared profile, global)
webux setup profile-color set joriel '#7c3aed'
webux setup profile-color set technostik '#0d9488'

# List configured colours / remove one (back to auto)
webux setup profile-color show
webux setup profile-color clear joriel
```

The map lives under `profile_colors` in the `_shared` webux tool config; edit
it by hand or with the commands above. A colour drives its background, a derived
lighter border and an accent shade.

## Tabs

The server starts at `http://localhost:8007` and redirects to the first available tab.

The top toolbar groups tabs into dropdowns (**Workspace** 📁, **Publish** 📤,
**Create** 🎨, **Observe** 👁, **More** 🧩) so it stays short as tabs are added.
A plugin declares its group via `WebuxPluginManifest.group`; ungrouped tabs
fall back to a built-in mapping, then to **More**. Deep links (`/tab_name`)
keep working unchanged.

### 📁 Files (`/fileviewer`)

Browse and edit config, data, and workdir files with a CodeMirror editor (Dracula theme).

- **Left sidebar**: expandable tree for `~/.config/fast-market`, `~/.local/share/fast-market`, and `workdir_root`
- **Extension filter**: show only yaml, yml, json, txt, sh, md (customizable, `.bak` hidden by default)
- **Content search**: filter tree to files containing a query string
- **Save**: writes file and creates a `.bak` backup automatically
- **Undo**: restores from the `.bak` backup

API prefix: `/api/fileviewer/`

### 📤 YT Poster (`/yt_poster`)

Review and batch-post YouTube comment replies from JSON batch files.

1. Enter a path relative to workdir (e.g., `replies.json`) and click **Load**
2. Select rows with checkboxes; click **Post selected** to invoke `youtube batch-comment-post`
3. Click **🔄** on a row to regenerate its reply via `prompt batch-apply`
4. Click **✏️** to edit a reply inline and save back to the JSON file
5. Navigate workdir history with **← Prev** / **Last →** buttons

**Input file format**: JSON array. Each object needs at minimum:
- For comments: `comment_text`, `reply` (or `generated_reply`), optionally `video_title`, `channel_name`, `view_count`
- For videos: `transcript`, `reply`, optionally `video_title`

A `.batch-post-report.json` file is written alongside the source file after each post.

API prefix: `/api/yt_poster/`

### ▶ Plan Editor (`/skill_runner`)

View and edit skill plan files (`*.run.yaml`) and their associated skill/prompt files.

1. Select a detected plan from the auto-discovered list (matches `*.run.yaml` in workdir) or enter a URL/path
2. The left panel lists the plan file, referenced skill directories, and associated prompts
3. Edit any file with CodeMirror (Save/Undo supported)
4. Filter by `.bak` visibility or search in file contents

API prefix: `/api/skill_runner/`

### 🎧 Sound Lab (`/soundlab`)

A test bench for the `sound` CLI, in three cards.

- **Speech** — pick a TTS engine (parsed live from `sound speak --help`), tweak its parameters, run a preset phrase or free text, compare attempts in the log console and the recent list.
- **🎵 Music** — pick a music engine (parsed from `sound music --help`), write a caption, optional lyrics (untick *instrumental*), duration and seed; presets fill a caption/lyrics pair. Long renders run as background jobs because ACE Music is ~6× realtime on an 8 GB card (30 s ≈ 3 min, 180 s ≈ 18 min): the page polls `/api/soundlab/music/status/<job_id>`, shows elapsed/ETA, streams the engine log, and keeps finished songs in its list, so switching tabs or reloading does not lose a render. One job at a time — this GPU runs one model at a time, and the same guard blocks TTS and lipsync. ACE Music readiness is checked before starting (venv python + `lm-*`/`dit`/`decoder` weights), and the page shows `sound models download acemusic --install` instead of failing after twenty minutes.
- **Talking head** — SadTalker lipsync from the last generated audio and a face image.

Songs are written to `<workdir>/soundlab/music_<engine>_<stamp>.wav`, with the lyrics beside them as `lyrics_<stamp>.txt`. `GET /api/soundlab/music/engines` also reports ACE Music readiness; `GET /api/soundlab/music/acemusic` returns `sound models status acemusic` (cached 30 s).

API prefix: `/api/soundlab/`

### 🎬 Video Lab

A tabbed lab organised into **Process**, **Merge**, **Podcast & Audio** and **Advertisement**.

- **Process** — pick a source video/audio and run silence removal / ASS / TXT / JSON transcription locally, via Modal, or Groq.
- **Merge** — concatenate compatible clips with stream copy (`video concat --copy`).
- **Podcast & Audio** — merge clips, remove silence and either extract OGG (`video extract-audio`) or loop a background video (`video podcast`).
- **Advertisement** — write a voice-over script: TTS audio is generated automatically with `sound speak`, images are picked from a configurable folder (⚙ Config → advertisement images folder) with per-image optional durations, output aspect 16:9/9:16, fit `resize`/`crop`/`pad`, and an optional YT-Thumbnail-style text overlay. The whole draft (script, TTS settings, image order, durations, aspect/fit, overlay, output) and last result are persisted server-side per profile in `<profile data>/webux/ads/draft.json` via `GET /ad/state` and `POST /ad/draft`, so a server restart restores the last attempt. Generated voices are cached by text + voice settings, so changing only images/aspect/overlay reuses the same TTS audio. The build runs `video slideshow` as a lab job (`POST /advertisement`, busy-guarded) and previews the resulting video and voice track.

API prefix: `/api/video_lab/`

### 👁 Monitor (from `monitor-cli`)

If `monitor-cli` is installed, a **Monitor** tab appears automatically, showing trigger logs, running status, and diagnostics. See `monitor-cli/README.md` for details.

### 🖼️ YT Thumbnail (from `image-cli`, Publish group)

If `image-cli` is installed, a **YT Thumbnail** tab appears automatically:
pick a working video (or leave it empty for the draft workspace), then compose
a 1280×720 thumbnail from a prompt plus up to 4 source images (multi-image `-R`
references), re-apply overlay text in the long_publish style, iterate with
small-change edits, and push to YouTube. **🎬 Suggest scene** / **💡 Suggest
title** reuse the video's transcript (transcribing it only when none exists)
and write their suggestions into the shared `*-long-meta.json` — the same keys
Long Publish fills during its thumbnail step, so the two tabs hand work back and
forth. Text you wrote in the Compose box is sent as a guideline on top of the
transcript (an untouched auto-filled suggestion is not). Files are versioned
`<stem>_thumb[_overlay]_<N>` next to the video. See `image-cli/README.md` for
details.

API prefix: `/api/yt_thumbnail/`

## Architecture

```
webux-cli/
├── cli/main.py          # Entry: discovers plugins + commands via entry points
├── core/
│   ├── server.py        # FastAPI app factory, nav injection, lazy mount middleware
│   └── security.py      # _assert_path_safe() — path containment guard
├── commands/
│   ├── serve/           # webux serve command
│   └── setup/           # webux setup group
└── webux/               # Tab plugins (registered via pyproject.toml entry points)
    ├── fileviewer/      # 📁 Files tab — read/write/search config & workdir files
    ├── yt_poster/       # 📤 YT Poster tab — batch post YouTube comments/videos
    ├── skill_runner/    # ▶ Plan Editor tab — load run.yaml plans, edit skill files
    └── soundlab/        # 🎧 Sound Lab tab — TTS test bench, music jobs, lipsync
```

**Plugin discovery**: `pyproject.toml` `[project.entry-points."fast_market.webux_plugins"]`. Each entry point must export `register(config: dict) -> WebuxPluginManifest`.

**Lazy loading**: plugin routers are mounted on first request to `/{name}` or `/api/{name}/...` — startup is fast regardless of plugin count.

## Troubleshooting

### "workdir is not configured" (404)
Run `toolsetup workdir init <path>` then `toolsetup workdir new` to create and activate a workdir.

### Port already in use
Use `--restart`: `webux serve --restart`. This sends SIGTERM to the process on the port.

### Tab does not appear
Reinstall the package after adding plugins: `pip install -e .`. Plugins register via Python entry points — changes to `pyproject.toml` require reinstall.

### `youtube` command not found (yt_poster)
Install `youtube-cli` from the monorepo (`pip install -e ./youtube-cli`) and ensure the venv is activated.

### Reply regeneration fails (yt_poster)
The `prompt batch-apply` command requires `prompt-cli` installed and a valid prompt template. Check `prompt list` and verify the `prompt-name` field in the JSON metadata.

## Development / Testing

```bash
cd webux-cli
pytest tests/ -v
```

See [AGENTS.md](AGENTS.md) for plugin architecture, security rules, and extension points.

# As a service
```bash
systemctl --user status webux.service
systemctl --user restart webux.service
```
