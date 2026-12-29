# sound-agent

## Purpose
AI sound generation CLI tool with TTS (NeuTTS Mini 1 by default, Kokoro, Qwen3-TTS, Sesame csm-1b, ResembleAI chatterbox) and music generation (ACE-Step 1.5, ACE Music v1 Flash, MusicGen). Provides a modular plugin system for multiple sound generation engines with CLI commands.

## Architecture Overview

```
sound-cli/
├── sound_entry/           # CLI entry point (NOT cli/!)
│   └── __init__.py        # Imports main from cli.main
├── core/                  # Core logic (models, config)
├── plugins/               # Engine plugins (neutts, kokoro, qwen3, csm, chatterbox, acestep, acemusic, musicgen)
├── commands/              # CLI commands (speak, music, models, prosody, charisma, normalize-volume, segment, transcribe)
└── common/                # Symlink to shared utilities
```

## Essential Components

### Core (`core/`)

| File | Purpose |
|------|---------|
| `models.py` | `TTSRequest`, `TTSResult`, `MusicGenResult`, `ProsodyResult`, `CharismaResult` dataclasses |
| `config.py` | Config loading and default values |

### Plugins (`plugins/`)

| File | Purpose |
|------|---------|
| `base.py` | `TTSPlugin` ABC, `MusicGenPlugin` ABC, `PluginManifest` |
| `neutts/plugin.py` | `NeuTTSPlugin` - default CPU-only TTS, multilingual, built-in voices and cached voice cloning |
| `kokoro/plugin.py` | `KokoroPlugin` - weighted voice mixing TTS |
| `kokoro/register.py` | Declares kokoro plugin to the system |
| `qwen3/plugin.py` | `Qwen3TTSPlugin` - dual-model voice design + cloning with stable reference caching |
| `qwen3/register.py` | Declares qwen3 plugin to the system |
| `csm/plugin.py` | `CsmPlugin` - Sesame csm-1b TTS, English-only, numeric speaker id voice |
| `csm/register.py` | Declares csm plugin to the system |
| `chatterbox/plugin.py` | `ChatterboxTTSPlugin` - ResembleAI chatterbox multilingual TTS, French default |
| `chatterbox/register.py` | Declares chatterbox plugin to the system |
| `acestep/plugin.py` | `AcestepPlugin` - ACE-Step 1.5 full songs via diffusers `AceStepPipeline` (in-process) |
| `acestep/register.py` | Declares acestep plugin to the system |
| `acemusic/plugin.py` | `AcemusicPlugin` - ACE Music v1 Flash full songs via `python -m acemusic.generate` in an isolated side venv |
| `acemusic/register.py` | Declares acemusic plugin to the system |
| `musicgen/plugin.py` | `MusicGenModelPlugin` - text-to-music generation |
| `musicgen/register.py` | Declares musicgen plugin to the system |

### Commands (`commands/`)

| File | Purpose |
|------|---------|
| `base.py` | `CommandManifest` dataclass |
| `helpers.py` | `build_engine()` - instantiates plugins from config |
| `speak/` | `sound speak` command |
| `music/` | `sound music` command |
| `models/` | `sound models download|status` - weights + isolated runtime for engines that ship their own model set (`acemusic`); `acemusic.py` holds the hub/uv logic, `register.py` the CLI wiring |
| `prosody/` | `sound prosody` command - `analysis.py` (signal processing/scoring) + `register.py` (CLI wiring) |
| `charisma/` | `sound charisma` command - reuses `prosody.analysis` + adds intonation/voice-quality proxies |
| `normalize_volume/` | `sound normalize-volume` command - dynamic (compressor-based) volume normalization against a cached reference level |
| `segment/` | `sound segment` command - word-aligned transcription (whisperx/faster-whisper or Groq) + scene cutting |
| `transcribe/` | `sound transcribe` command - `analysis.py` (local faster-whisper, Groq + Cloudflare hosted) + `register.py` (CLI wiring) |
| `scoring.py` | Shared `target_band_score()` / `inverse_band_score()` curves used by both `prosody` and `charisma` |

## Core Responsibilities

### Text-to-Speech
- Accept text input with voice and speed parameters
- Default engine: `neutts` (NeuTTS Mini 1, CPU-only, no PyTorch, 24 kHz mono). It has no speed parameter (`--speed` ignored; `--accelerate` still works) and disables NeuTTS telemetry unless `neutts.telemetry: true`. Cloning needs both `clone` and `ref_text`; encoded voices are cached at `<sound cache>/neutts/<hash>.mtv` keyed by model, language, transcript and recording bytes. The package and model need Hugging Face access: accept the model terms and run `hf auth login` once.
- Support multiple TTS engines (kokoro with voice embeddings, qwen3 with voice design)
- Weighted voice mixing for kokoro (e.g. `am_michael*0.7,am_fenrir*0.3`)
- Natural language voice descriptions for qwen3
- **Qwen3 stable voice system**: dual-model architecture (VoiceDesign + Base) with hash-based reference caching
- Optional voice cloning via `clone` + `ref_text` config keys
- Three text sources: positional argument, `--file` path, or stdin pipe
- Save WAV output to workdir

### Music Generation
- Accept text prompts with duration control
- Default engine: `acemusic` (ACE Music v1 Flash, whole songs — vocals and instruments); `acestep` (ACE-Step 1.5 XL turbo via diffusers, in-process) and `musicgen` are the alternatives
- `acestep` and `acemusic` sing a full song when given `--lyrics` / `--lyrics-file`, otherwise they are instrumental; `musicgen` is prompt-only
- `--seed` is supported by every engine that accepts it (`acestep`, `acemusic`); engines absorb unknown kwargs
- `acemusic` (ACE Music v1 Flash) is out-of-process: it shells out to `python -m acemusic.generate` in an isolated side venv (`~/.venvs/fast-market-acemusic`, `acemusic.python` to override), reads the session's `music.wav` and returns it at 48 kHz. It needs its weights (`ACE-Music/ACE-Music-V1-Flash`, 8 GB for INT4+dit+decoder) and that venv up front — `sound models download acemusic [--install]`; nothing auto-downloads on first use. `acemusic.staged: auto` unloads the LM before the audio models below 10 GB VRAM, `precision: auto` picks INT4 below 12 GB. Its `[Instrumental]` default is sent as empty lyrics (ACE Music's spelling), and `acemusic.extra` forwards extra `generate` flags (`--abc`, `--whole-song`)
- Quantization and offload are resolved from `acestep.quantization` / `acestep.cpu_offload` by `resolve_quantization()` / `resolve_offload()`; `auto` = nf4 when `bitsandbytes` is importable (otherwise sequential offload below 16 GB VRAM), and the two cannot be combined
- `acemusic` treats `--duration` as a hint: the model plans the arrangement and can return a longer song, so the plugin returns the file as written and `duration_secs` reflects the real length (measured: 12 s requested → 45 s song, 87 s load + 129 s generation)
- Engine resolution: `--engine` → `default_music_engine` → `default_engine` (only if it is a music engine) → `acemusic` → first music engine (`commands/helpers.py:resolve_music_engine`)
- Save WAV output to workdir; plugins return 1-D mono or 2-D `(frames, channels)` tensors (the `soundfile.write` layout)

### Prosody Analysis
- Accept an audio or video file (video audio is extracted via `ffmpeg` subprocess)
- Score pitch/intonation, loudness dynamics, pausing/rhythm, and speaking rate via `librosa` (pyin, RMS, silence splitting, onset detection) — no ML model, fully offline
- Each dimension is scored 0-100 against a heuristic "ideal band" (see `commands/prosody/analysis.py` constants), then combined into a weighted `global_score`
- Plugin-free: this is a pure analysis command, not a swappable engine — see Extension Points below

### Charisma Analysis
- Builds on `sound prosody`: calls `score_prosody()` directly for pitch/energy/rhythm/rate, then adds intonation dynamism (rate of F0 direction reversals) and voice-quality proxies (spectral centroid resonance, harmonic-vs-percussive clarity via HPSS, F0/RMS frame-to-frame perturbation as jitter/shimmer proxies)
- Combines into `charisma_score` with 70% prosody / 20% voice quality / 10% derived "other" weighting (see `commands/charisma/analysis.py` constants)
- `percentile_estimate` and the `notes` strengths/weaknesses summary are explicitly labeled approximations, not validated against real normative or population data — do not present them as more precise than that when extending this feature
- Voice-quality proxies are **not** clinical Praat-style jitter/shimmer/HNR (that needs `parselmouth`, not installed) — if true clinical-grade measurement is ever needed, that's a deliberate new dependency decision, not a silent swap

### Volume Normalization
- `sound normalize-volume set-reference <file>` measures a reference file's mean volume (`ffmpeg -af volumedetect`, dBFS) **once** and caches it in `~/.config/fast-market/sound/config.yaml` under `normalize_volume: {reference_path, reference_mean_volume_db}` — later `apply` runs never re-analyze the reference
- `sound normalize-volume apply <video> [-o output]` measures the target video's current mean volume, then applies dynamic-range compression + makeup gain (`ffmpeg`'s `acompressor` filter, threshold=-30dB, ratio=4, attack=20ms, release=200ms) sized to close the gap to the reference, writing a new file by default (`<name>_normalized<ext>`) with the video stream copied untouched
- Ported from YouTools' `normalize_full_audio()` (`lib/video_utils.py`, used by its `directpublish` plugin) because a flat mean-based gain shift is wrong when a video mixes sections of very different loudness (e.g. voice narration + a louder commented clip) — compression reacts within the file instead of shifting everything by one flat number
- **Bug fixed while porting**: the original computed `makeup_gain` in dB but passed it directly into `acompressor`'s `makeup=` parameter, which is a **linear** multiplier (range 1-64), not dB — `commands/normalize_volume/analysis.py:compute_makeup_gain()` converts `10 ** (gain_db / 20)` before clamping. Threshold/ratio/attack/release and the overall algorithm are otherwise unchanged from the reference implementation
- `set-reference SOURCE` also accepts a YouTube URL (watch/`youtu.be`/`shorts`, detected via `common/youtube/utils.py:extract_video_id()`, shared with `youtube-cli`/`corpus-cli`) instead of a local file. Only the first `--duration` seconds (default 60s) are downloaded via `yt_dlp`'s `download_ranges` (HTTP range requests against YouTube's DASH streams — the same `yt_dlp.YoutubeDL(...)` library pattern as `common/youtube/transport.py`/`youtube-cli/commands/get_video`), not the whole video; the temp clip is deleted after measuring, and the config's `reference_path` stores the original URL (not the discarded temp path) as a label. Requires the optional `youtube` extra (`pip install 'sound-agent[youtube]'`)
- `sound normalize-volume measure <file> [-F json|text|yaml]` reports a file's current mean volume without changing anything — read-only wrapper around `measure_mean_volume()`, used by callers (e.g. `webux-cli`'s charisma UI) that want to display/cache a volume score independent of normalizing
- `apply` also re-measures the file it just wrote (`Output volume:` line) and reports it alongside `Input volume:`/`Reference:`/`Makeup gain:` — this is a self-check: the reported output dB is read back from the actual output file's audio, not just computed from the makeup gain, so a caller (or a human) can immediately see the real before/after numbers rather than trusting that the ffmpeg command did what was asked
- **Closed-loop correction pass (`residual_correction_gain`/`apply_flat_gain` in `commands/normalize_volume/analysis.py`)**: `compute_makeup_gain()` is an *open-loop* estimate from a single before/after mean-volume gap — it can't predict how much the compressor's own ratio-based attenuation (on any content above `THRESHOLD_DB`) will additionally reduce the mean. For files with a wide dynamic range (quiet overall but with loud passages), that reduction can outweigh the makeup boost entirely, landing the result further from the target than the input was (real case: -25.2dB input, -16.0dB target, single-pass output only reached -23.3dB). Fix: after the compressor pass, `apply` measures the real output and — if it's off target by more than `CORRECTION_TOLERANCE_DB` (0.5dB) — runs one more flat-gain pass (`volume=XdB` only, no further compression) to close the exact residual, printed as a `Correction:` line. This preserves the compressor's per-section dynamic shaping (verified: a mixed quiet/loud test file still ends up with its two sections ~18dB apart post-normalization, not flattened to one number) while guaranteeing the *overall* file lands within tolerance of the reference regardless of its dynamic profile.
  - The correction pass includes `alimiter=limit=0.891:level=false` as a safety ceiling (~-1dBTP, a standard margin for lossy-codec encode overshoot) — a positive correction can push already-loud peaks toward 0dBFS/clipping, and a real test case did land at `max_volume: 0.0 dB` (borderline) before this was added. **Gotcha discovered here**: `alimiter`'s `level` option defaults to `true` ("auto level"), which re-optimizes output gain back up toward full scale regardless of what `limit=` is set to — `level=false` is required for `limit` to actually act as a hard ceiling

### Transcription
- `sound transcribe FILE [-o out.txt -F json|text|srt --language --model --engine --modal]` transcribes an audio or video file (video audio extracted via `ffmpeg`) to text + timestamped segments
- Engines: `local` (faster-whisper, `pip install 'sound-agent[transcribe]'`), `modal` (same model on Modal remote infra, `--modal` flag or `--engine modal`), `groq` (hosted `whisper-large-v3-turbo`, needs `GROQ_API_KEY`), `cloudflare` (hosted `@cf/openai/whisper-large-v3-turbo`, needs `CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_API_TOKEN`)
- `--engine auto` (default) resolves to groq if `GROQ_API_KEY` is set, else cloudflare if its credentials are set (env first, `transcribe.cloudflare` config fallback), else local — Modal is never auto, it requires `--modal`
- `.env` is loaded best-effort from the repo root and cwd so keys work without exporting
- Cloudflare returns text only (no word timestamps), so its `segments` fall back to one segment spanning the `ffprobe` duration

### Plugin System
- Auto-discover plugins from `plugins/*/register.py`
- Two distinct plugin types: `TTSPlugin` and `MusicGenPlugin`
- Commands filter engines by type using `issubclass` checks
- Each plugin declares its capabilities via `PluginManifest`

### Configuration
- XDG-compliant config path: `~/.config/fast-market/sound/config.yaml`
- Common workdir from `~/.config/fast-market/common/config.yaml`
- Engine-specific settings (voice, speed, model, duration)
- Default engine and per-engine defaults

## Configuration Schema

```yaml
# ~/.config/fast-market/sound/config.yaml

default_engine: neutts
default_music_engine: acemusic

neutts:
  model: neuphonic/neutts-mini-1
  language: en
  voice: null              # null = built-in default voice for the language
  seed: null
  n_threads: 0             # 0 = automatic
  telemetry: false
  revision: null
  clone: null              # 5-8s reference recording
  ref_text: null           # exact transcript (required with clone)

kokoro:
  voice: am_michael*0.7,am_fenrir*0.3
  speed: 1.0
  language: en

qwen3:
  voice: "A warm, friendly male voice with a professional tone"
  language: en
  voice_design_model: Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign
  base_model:          Qwen/Qwen3-TTS-12Hz-1.7B-Base
  clone: null            # path to reference .wav for voice cloning
  ref_text: null         # transcript of clone audio (ICL mode)

csm:
  model: sesame/csm-1b   # English-only, gated on HF (or unsloth/csm-1b)
  voice: "0"             # numeric speaker id
  language: en
  exaggeration: 0.5      # expressivity 0-2, mapped to sampling temperature (0.5 = csm default 0.9)
  device: auto
  dtype: auto
  clone: null            # 0-shot reference audio prepended as context turn
  ref_text: null         # transcript of the clone audio

chatterbox:
  language: fr           # language_id (23 supported: fr, en, es, de, ...)
  exaggeration: 0.5      # expressivity 0-2
  cfg_weight: 0.5
  temperature: 0.8
  device: auto
  clone: null            # 0-shot: reference audio only (no transcript); conditionals cached in sound cache

acestep:
  model: ACE-Step/acestep-v15-xl-turbo-diffusers
  duration: 30.0            # seconds (10-600)
  lyrics: "[Instrumental]"  # fallback when no --lyrics is given
  vocal_language: en
  num_inference_steps: 8
  guidance_scale: 1.0       # ignored by turbo checkpoints
  shift: 3.0
  dtype: bfloat16
  device: cuda
  quantization: auto        # auto|nf4|int8|none (auto = nf4 when bitsandbytes is installed)
  cpu_offload: auto         # auto|false|model|sequential (quantization + offload can't combine)
  vae_tiling: true
  attention_backend: null   # "flash" needs flash-attn
  extra: {}                 # forwarded verbatim to AceStepPipeline.__call__

musicgen:
  model: facebook/musicgen-medium
  duration: 5.0

acemusic:                     # ACE Music v1 Flash (out-of-process, own venv + 8 GB weights)
  python: null                # default: ~/.venvs/fast-market-acemusic/bin/python
  build_python: null          # interpreter that builds the venv (default: this CLI's, never conda)
  models: null                # default: <sound cache>/acemusic/models  (lm-int4|lm-int8|lm, dit, decoder)
  sessions: null              # default: <sound cache>/acemusic/sessions
  precision: auto             # auto|int4|int8|bf16 — auto = int4 below 12 GB VRAM, int8 below 22, else bf16
  lm_backend: vllm            # vllm|transformers|nanovllm (transformers ⇒ bf16 lm, no --bits)
  staged: auto                # auto|true|false — auto = true below 10 GB VRAM (one model set loaded)
  duration: 180.0             # seconds (capped at 600)
  timeout: 1800               # per-song subprocess cap
  keep_sessions: true          # keep <sessions>/<id>/music.wav after reading it
  extra: []                   # extra `acemusic.generate` flags

transcribe:
  model: medium            # faster-whisper size for local/modal
  language: auto
  cloudflare:
    account_id: null      # or CLOUDFLARE_ACCOUNT_ID env
    api_token: null       # or CLOUDFLARE_API_TOKEN env
    model: "@cf/openai/whisper-large-v3-turbo"

output_format: wav
```

### Per-Language Overrides

Engine sections can include a `languages` map. When `--language` / `-L` matches a key, its values merge on top of the parent config — useful for assigning different voices per language.

```yaml
kokoro:
  voice: am_michael*0.7,am_fenrir*0.3
  speed: 1.0
  language: en
  languages:
    fr:
      voice: ff_siwis
    ja:
      voice: jf_alpha,jf_gongitsune*0.5
      speed: 1.2

qwen3:
  voice: "A warm, friendly male voice"
  language: en
  languages:
    fr:
      voice: "Une voix féminine douce"
    zh:
      voice: "A warm female Chinese voice"
```

## Stable Voice System (Qwen3)

The Qwen3 plugin uses two HuggingFace models:

| Model | Config key | Purpose |
|-------|-----------|---------|
| `Qwen3-TTS-12Hz-1.7B-VoiceDesign` | `voice_design_model` | Creates reference audio from NL description via `generate_voice_design()` |
| `Qwen3-TTS-12Hz-1.7B-Base` | `base_model` | Clones reference via `generate_voice_clone()` for stable TTS |

### Voice identity

A SHA‑256 hash (first 16 hex chars) is computed from a composite key:

| Scenario | Key |
|----------|-----|
| No clone | `voice` (the description string) |
| With clone | `voice||clone_path||ref_text` |

If the cached reference exists at `~/.cache/fast-market/sound/ref_voices/{hash}.wav` it is reused; otherwise a new one is generated.

### Reference creation

| Config | Model used | Method |
|--------|-----------|--------|
| No clone | VoiceDesign | `generate_voice_design(instruct=voice, do_sample=False)` |
| Clone (+ ref_text) | Base | `generate_voice_clone(ref_audio=clone, ref_text=ref_text)` → ICL mode |
| Clone (no ref_text) | Base | `generate_voice_clone(ref_audio=clone, x_vector_only_mode=True)` |

### Synthesis (always)

```python
base_model.generate_voice_clone(text=user_text, ref_audio=ref_path, ref_text=REFERENCE_TEXT)
```

## Commands

| Command | Description |
|---------|-------------|
| `sound speak "hello"` | Synthesize speech with default engine |
| `sound speak -f script.txt` | Read text from file |
| `echo "hi" \| sound speak` | Pipe text via stdin |
| `sound speak "hello" -e qwen3 -L French` | TTS with language |
| `sound speak "hi" --voice "am_michael" --speed 1.5` | Kokoro with options |
| `sound music "lofi beat"` | Generate music from prompt (default engine: acemusic) |
| `sound music "jazz" -d 10` | Music with custom duration |
| `sound music "pop" --lyrics "[Verse]\n..." -S 42` | ACE-Step vocal track with lyrics and seed |
| `sound music "ambient" -e musicgen -d 10` | Force MusicGen |
| `sound models download acemusic --install` | Build the ACE Music venv and download its 8 GB of weights |
| `sound models download acemusic --dry-run` | Report what the download would fetch, nothing else |
| `sound models status acemusic` | Venv, versions, weights, resolved precision/staged |
| `sound music "jazz trio" -e acemusic -d 30` | ACE Music song (needs the models above) |
| `sound prosody speech.wav` | Prosody analysis with global 0-100 score |
| `sound prosody talk.mp4 --format json` | Prosody analysis of a video's audio track |
| `sound charisma speech.wav` | Charisma analysis with global 0-100 score |
| `sound charisma talk.mp4 --format json` | Charisma analysis of a video's audio track |
| `sound normalize-volume set-reference good_take.mp4` | Analyze and cache the reference volume level once |
| `sound normalize-volume set-reference https://youtu.be/VIDEO_ID` | Same, but download only the first 60s of a YouTube video (`-d` to change) |
| `sound normalize-volume apply quiet.mp4` | Dynamically normalize a video's volume against the cached reference → `quiet_normalized.mp4` |
| `sound transcribe speech.wav` | Transcribe with auto engine (groq > cloudflare > local) |
| `sound transcribe talk.mp4 -F srt -o subs.srt` | Transcribe a video's audio track to SRT |
| `sound transcribe speech.wav -e local -m small` | Local faster-whisper with explicit model size |
| `sound transcribe speech.wav --modal` | faster-whisper on Modal remote infra |
| `sound normalize-volume apply quiet.mp4 -o out.mp4` | Normalize to an explicit output path |
| `sound --show-completion` | Print shell completion script |
| `sound --install-completion` | Install shell completion |

## Engine Interfaces

### TTSPlugin

```python
class TTSPlugin(ABC):
    name: str
    @abstractmethod
    def synthesize(self, text: str, voice: str, speed: float, **kwargs) -> tuple[torch.Tensor, int]:
        """Returns (audio_tensor, sample_rate)."""
```

### MusicGenPlugin

```python
class MusicGenPlugin(ABC):
    name: str
    @abstractmethod
    def generate(self, prompt: str, duration: float, **kwargs) -> tuple[torch.Tensor, int]:
        """Returns (audio, sample_rate). Audio is (frames,) mono or (frames, channels) stereo.
        May receive lyrics=, seed=, verbose=. Ignore what you do not support."""
```

## Voice Mixing (Kokoro)

The `_parse_voice_string()` utility parses voice strings into weighted embeddings:

```
"am_michael*0.7,am_fenrir*0.3"
  → names=["am_michael", "am_fenrir"], weights=[0.7, 0.3]
  → weighted_embedding = voice_embedding(am_michael) * 0.7
                        + voice_embedding(am_fenrir) * 0.3
```

If weights are omitted, they are normalized equally. If only some have weights, unweighted voices split the remaining weight evenly.

## Dependencies & Integration

### External Dependencies
- `torch` - tensor operations and model inference
- `click` - CLI framework
- `pyyaml` - config loading
- `soundfile` - audio file I/O
- `librosa` - prosody/charisma analysis (pitch, energy, rhythm, voice quality)
- `ffmpeg` (system binary) - audio extraction from video for `prosody`/`charisma`; `volumedetect`/`acompressor` audio filters for `normalize-volume`
- `faster-whisper` - local + Modal transcription (`transcribe` extra); Modal image pre-downloads the `medium` model
- `requests` - Groq + Cloudflare hosted transcription (`transcribe` extra)
- `python-dotenv` - repo-root `.env` loading for API keys (`transcribe` extra)
- `neutts` - NeuTTS Mini 1 TTS engine (core dependency, default engine; CPU-only)
- `kokoro` - Kokoro TTS engine (optional)
- `qwen-tts` - Qwen3-TTS engine (optional)
- `transformers` - MusicGen model and ACE-Step text encoder (core dep)
- `diffusers` - ACE-Step 1.5 `AceStepPipeline` (optional, `acestep` extra)
- `accelerate` - model CPU offloading so ACE-Step fits consumer GPUs (optional, `acestep` extra)
- `bitsandbytes` - nf4/int8 quantization of the ACE-Step DiT for 8 GB cards (optional, install separately)
- `yt-dlp` - downloads a partial (first N seconds) YouTube clip for `normalize-volume set-reference <url>` (optional, `youtube` extra)
- `huggingface_hub` - downloads the ACE Music weights for `sound models download acemusic` (optional, `acemusic` extra)
- `uv` + `git` (system binaries) - build the ACE Music inference environment (`sound models download acemusic --install`)

### Integrations
- Imports from `common/` (cli, core, registry)
- Plugin system follows the fast-market agent pattern
- Config uses XDG paths from common
- Output goes to common workdir

## Do's

- Use `build_engine()` from helpers to construct plugins
- Use `load_sound_config()` for config with defaults
- Use `out()` for consistent output formatting
- Use `**kwargs` to absorb future engine options
- Filter engine choices by `issubclass` checks (TTS vs music)

## Don'ts

- Hardcode plugin names - use manifests
- Hardcode paths - use XDG from common
- Call TTS methods on music engines or vice versa
- Swallow exceptions - FAIL LOUDLY
- Use global state for engine instances

## Extension Points

### Add New TTS Engine

1. Create `plugins/your_engine/plugin.py` implementing `TTSPlugin`
2. Create `plugins/your_engine/register.py` returning `PluginManifest`
3. Add engine config defaults to `core/config.py`
4. Engine auto-appears in `speak` command choices

### Add New Music Engine

1. Create `plugins/your_engine/plugin.py` implementing `MusicGenPlugin`
2. Create `plugins/your_engine/register.py` returning `PluginManifest`
3. Add engine config defaults to `core/config.py`
4. Engine auto-appears in `music` command choices
5. Read the config for your engine as `config["your_engine"]` — plugins receive the whole config dict, not their section

### Add New CLI Command

1. Create `commands/your_command/` with `__init__.py` and `register.py`
2. Implement `register(plugin_manifests) -> CommandManifest`
3. Registry auto-discovers and registers

Not every command needs the plugin/engine system — `prosody` is a plain analysis
command with no swappable engines, so its `register()` simply ignores
`plugin_manifests` (matches the `music`/`speak` signature for consistency, but
ignores unused arg instead of wiring an engine).

### Environment pins per engine

| Engine | Constraint | Handling |
|--------|-----------|----------|
| csm | csm-1b under transformers 5.20.x produces truncated garbage audio (fixed upstream by 5.23); the `--clone` MKV/audio decoding needs `torchcodec>=0.3.0` (wav references only, or install torchcodec) | Run environments must pin `transformers>=5.23.0`. Verified under 5.23.0 (pyenv and repo venv): output transcribes back to the input text. |
| qwen3 | qwen-tts 0.1.1 pins `transformers==4.57.3`; breaks under transformers >= 5 (Mimi refactor loses speech-tokenizer weights) | `plugins/qwen3/plugin.py` delegates generation to the side venv `~/.venvs/fast-market-qwen3` (built with `--system-site-packages` + `transformers==4.57.3`) via `plugins/qwen3/runner.py`; override with the `venv_python` key of the qwen3 config section. In-process only under transformers 4.x. |
| chatterbox | chatterbox-tts pins `torch==2.6.0` / `transformers==5.2.0` on py<=3.12; never pip-install it into an env running other engines | `plugins/chatterbox/plugin.py` delegates to the side venv `~/.venvs/fast-market-chatterbox` (`--system-site-packages` + `pip install chatterbox-tts`) via `plugins/chatterbox/runner.py` whenever that venv python exists; override with the `venv_python` key of the chatterbox config section. In-process otherwise (no recursion: the runner sets `_SOUND_CHATTERBOX_RUNNER`). |
| acemusic | needs `torch>=2.14`, `transformers>=5.20`, CUDA vLLM and Python >=3.12; incompatible with the rest of sound-agent. A **conda** interpreter must not build it: conda's `libstdc++` lacks `GLIBCXX_3.4.32`, so flashinfer's JIT kernels fail to load (`Failed to load dynamic shared library …/sampling.so`) while vLLM starts | `commands/models/acemusic.py:install_environment()` clones tag `v0.1.2` into `<sound cache>/acemusic/src` and runs `UV_PROJECT_ENVIRONMENT=~/.venvs/fast-market-acemusic uv sync --locked --no-dev --python <build_python> --extra pytorch --extra vllm` (upstream's own lock, not a fresh resolve). `resolve_build_python()` uses this CLI's interpreter unless `sys.base_prefix` mentions conda, then `/usr/bin/python3.12`; `acemusic.build_python` overrides. The venv is rebuilt when `pyvenv.cfg`'s `home` no longer matches. Never `--system-site-packages`: this venv must not see the host's torch/transformers. Override the runtime interpreter with `acemusic.python`. |

## Related Documentation

- See `_doc/BUILD_NEW_AGENT_CLI.md` for the agent architecture pattern
- See `.doc/GOLDEN_RULES.md` for architectural principles
- See `common/core/registry.py` for plugin discovery
