# sound-agent

AI sound generation CLI tool with TTS (NeuTTS Mini 1 by default, Kokoro, Qwen3-TTS, Sesame csm-1b, ResembleAI chatterbox) and music generation (ACE-Step 1.5, MusicGen) support. Generate speech and music from text prompts using multiple engine plugins.

## Installation

```bash
# Install from source
cd sound-agent
pip install -e .

# Install with all engines
pip install -e ".[kokoro,qwen3,csm,chatterbox,acestep,acemusic,musicgen,transcribe,dev]"

# Install with only specific engines
pip install -e ".[kokoro]"       # just kokoro TTS
pip install -e ".[acestep]"      # just ACE-Step 1.5 music generation
pip install -e ".[musicgen]"     # just MusicGen music generation
```

ACE Music v1 Flash is the exception: its inference stack (`torch>=2.14`, `transformers>=5.20`,
CUDA vLLM, Python 3.12) cannot share this environment. It runs in its own venv, created by
`sound models download acemusic --install` — see [ACE Music v1 Flash](#ace-music-v1-flash).

### Prerequisites

- Python 3.11 or higher
- CUDA-compatible GPU recommended for Qwen3-TTS, ACE-Step and MusicGen
- NeuTTS Mini 1 (default) and Kokoro run on CPU without a GPU

## Configuration

Configuration is stored in XDG-compliant paths under the `fast-market` namespace:

- **Common config**: `~/.config/fast-market/common/config.yaml` (workdir shared across all tools)
- **Tool config**: `~/.config/fast-market/sound/config.yaml`
- **Cache directory**: `~/.cache/fast-market/sound/`

### Configuration File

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
  telemetry: false         # anonymous usage counts off by default
  revision: null
  clone: null              # 5-8s reference recording for cloning
  ref_text: null           # exact transcript of the recording (required with clone)

kokoro:
  voice: am_michael*0.7,am_fenrir*0.3   # weighted voice mix
  speed: 1.0
  language: en                          # ISO 639-1: en, en-gb, es, fr, hi, it, pt, ja, zh

qwen3:
  voice: "A warm, friendly male voice with a professional tone"
  language: en                          # ISO 639-1: en, zh, ja, ko, de, fr, ru, pt, es, it
  voice_design_model: Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign   # creates reference
  base_model:          Qwen/Qwen3-TTS-12Hz-1.7B-Base          # stable TTS
  clone: null            # path to reference audio for voice cloning
  ref_text: null         # transcript of clone audio (ICL mode)

acestep:
  model: ACE-Step/acestep-v15-xl-turbo-diffusers
  duration: 30.0           # seconds (10-600)
  lyrics: "[Instrumental]" # default when no --lyrics is given
  vocal_language: en       # must match the lyrics language
  num_inference_steps: 8   # turbo default
  guidance_scale: 1.0      # ignored by turbo (guidance-distilled)
  shift: 3.0
  dtype: bfloat16
  device: cuda
  quantization: auto       # auto|nf4|int8|none — nf4 keeps the DiT in ~4-bit VRAM
  cpu_offload: auto        # auto|false|model|sequential — swaps modules to CPU
  vae_tiling: true         # bounded decode memory for long tracks
  attention_backend: null  # e.g. "flash" when flash-attn is installed

musicgen:
  model: facebook/musicgen-medium
  duration: 5.0

acemusic:                  # ACE Music v1 Flash — own venv, 8 GB of weights
  python: null             # default: ~/.venvs/fast-market-acemusic/bin/python
  build_python: null       # interpreter that builds the venv (default: this CLI's, never conda)
  models: null             # default: <cache>/sound/acemusic/models
  sessions: null           # default: <cache>/sound/acemusic/sessions
  precision: auto          # auto|int4|int8|bf16 (auto: int4 <12 GB VRAM, int8 <22, else bf16)
  lm_backend: vllm         # vllm|transformers|nanovllm
  staged: auto             # auto|true|false (auto: true below 10 GB VRAM)
  duration: 180.0          # seconds (capped at 600)
  timeout: 1800            # per-song subprocess cap
  keep_sessions: true      # keep the session's music.wav after reading it
  extra: []                # extra `acemusic.generate` flags

transcribe:
  model: medium            # faster-whisper size for local/modal
  language: auto
  cloudflare:
    account_id: null      # or CLOUDFLARE_ACCOUNT_ID env
    api_token: null       # or CLOUDFLARE_API_TOKEN env
    model: "@cf/openai/whisper-large-v3-turbo"
  tinyasr:                 # local TinyASR engine (--engine tinyasr)
    binary: null           # default: ~/.cache/fast-market/stt/tinyasr/bin/tinyasr-run
    model_dir: null        # default: ~/.cache/fast-market/stt/tinyasr/models
    beam: 4
    threads: null
    para: false

output_format: wav
```

Output files are written to the common config `workdir` (set in `~/.config/fast-market/common/config.yaml`).

### Stable Voice System (Qwen3)

Qwen3 uses a **dual-model architecture** for stable, reproducible voices:

1. **VoiceDesign model** (`voice_design_model`) — generates a reference audio from a natural-language voice description
2. **Base model** (`base_model`) — clones that reference for every TTS request, guaranteeing the same timbre

The voice identity is **hashed** from the voice description (+ optional `clone` config). A cached reference is stored at `~/.cache/fast-market/sound/ref_voices/{hash}.wav`. As long as none of `voice`, `clone`, or `ref_text` change, the same reference is reused.

When you change the voice description, a new hash is computed and a new reference is generated automatically.

#### Voice Cloning

Set `clone` to a `.wav` file path and optionally `ref_text` to its transcript:

```yaml
qwen3:
  voice: "A warm, friendly male voice"
  clone: /path/to/recording.wav
  ref_text: "Transcript of the recording"
```

The workflow:
1. **Base model** clones the voice from the reference audio
2. If `ref_text` is provided, ICL (In-Context Learning) mode is used for better quality; otherwise x‑vector only
3. The result is cached and reused for stable TTS

**Log messages** on stderr indicate whether a new reference is being generated or a cached one is used.

### Per-Language Overrides

You can define engine-specific settings for individual languages under a `languages` key. When `--language` matches a key, its values override the top-level engine config. Fields not specified fall back to the parent block.

```yaml
kokoro:
  voice: am_michael*0.7,am_fenrir*0.3     # fallback for unspecified languages
  speed: 1.0
  language: en
  languages:
    fr:
      voice: ff_siwis
    ja:
      voice: jf_alpha,jf_gongitsune*0.5
      speed: 1.2
    zh:
      voice: zf_xiaobei

qwen3:
  voice: "A warm, friendly male voice"
  language: en
  languages:
    fr:
      voice: "Une voix féminine douce et élégante"
      language: fr
    zh:
      voice: "A warm female Chinese voice"
```

Usage:
```bash
# picks am_michael*0.7,am_fenrir*0.3 (top-level)
sound speak "Hello"

# picks ff_siwis from languages.fr
sound speak "Bonjour" -L fr

# picks jf_alpha,jf_gongitsune*0.5 with speed 1.2 from languages.ja
sound speak "こんにちは" -L ja
```

## Commands

| Command | Description |
|---------|-------------|
| `sound speak "text"` | Synthesize speech from text |
| `sound speak "text" -e qwen3 -v "description"` | TTS with voice design |
| `sound speak "text" -e kokoro -v "am_michael" --speed 1.5` | Kokoro with options |
| `sound speak "text" -e csm -v "0"` | Sesame csm-1b, English-only, numeric speaker id |
| `sound speak "Salut" -e chatterbox -L fr` | Chatterbox multilingual (French default) |
| `sound music "lofi piano track"` | Generate music from prompt (default engine: ACE-Step) |
| `sound music "upbeat electronic" -d 10` | Music with custom duration |
| `sound music "pop anthem" --lyrics "[Verse]\n..."` | Vocal track with lyrics |
| `sound music "ambient" -e musicgen -d 10` | MusicGen instead of the default engine |
| `sound models download acemusic --install` | Build the ACE Music venv and download its weights (8 GB) |
| `sound models download acemusic --dry-run` | Show what the download would fetch, without fetching |
| `sound models status acemusic` | Venv, versions, weight sizes, resolved precision/staged |
| `sound music "jazz trio" -e acemusic -d 30` | ACE Music v1 Flash song |
| `sound prosody speech.wav` | Analyze prosody, print a global 0-100 score |
| `sound prosody clip.mp4 --format json` | Prosody analysis of a video's audio track |
| `sound charisma speech.wav` | Estimate vocal charisma, print a global 0-100 score |
| `sound charisma clip.mp4 --format json` | Charisma analysis of a video's audio track |
| `sound transcribe speech.wav` | Transcribe audio to text (auto: groq > cloudflare > local) |
| `sound transcribe talk.mp4 -F srt -o subs.srt` | Transcribe a video's audio track to SRT |
| `sound transcribe speech.wav --modal` | Transcribe with faster-whisper on Modal |
| `sound transcribe talk.mp4 -e tinyasr -l auto` | Local TinyASR (French/English; auto uses tinylid) |

### `sound speak [TEXT]`

Synthesize speech from text using a TTS engine. Text can come from three sources:

1. **Positional argument** — `sound speak "Hello world"`
2. **File** — `sound speak -f script.txt`
3. **Stdin pipe** — `echo "Hello world" | sound speak`

| Option | Short | Description |
|--------|-------|-------------|
| `--file` | `-f` | Read text from a file |
| `--engine` | `-e` | TTS engine: `neutts` (default), `kokoro`, `qwen3`, `csm` (English-only) or `chatterbox` |
| `--voice` | `-v` | Voice spec (semantics depend on engine) |
| `--speed` | `-s` | Playback speed, default 1.0 (kokoro only) |
| `--output` | `-o` | Output path (default: workdir/speak\_\<timestamp\>.wav) |
| `--language` | `-L` | Language (ISO 639-1 shorthand like `en`, `fr`, `es`, `ja`, `zh`) |
| `--exaggeration` | | Expressivity 0.0–2.0, default 0.5 (chatterbox native; csm maps it to sampling temperature; overrides config) |
| `--accelerate` | `-a` | Post-processing time-stretch factor (0.25–4.0, e.g. 1.5 = 50% faster). Pitch-preserved phase vocoder, works with any engine. |
| `--format` | `-F` | Output format: `json` or `text` |

**Voice semantics by engine:**
- **neutts**: No named voice by default — the first built-in voice for `--language` is used. Set `--voice` to a built-in name (English: `amelia` or `oscar`; French: `camille` or `louis`; see the [voice list](https://github.com/neuphonic/neutts/blob/main/neutts/voices/VOICES.md)). Optional `--clone` + `--ref-text` clone a voice from a 5–8 s recording; encoded voices are cached under the sound cache and reused. `--speed` is ignored (the engine has no speed parameter); use `--accelerate` for pitch-preserving time-stretch.
- **kokoro**: Weighted voice mix. Format: `name[*weight,...]`. Example: `am_michael*0.7,am_fenrir*0.3`. Weights are normalized to sum to 1.0. A single name like `am_michael` uses that voice directly. Use `--language` for multilingual TTS: `en`, `en-gb`, `es`, `fr`, `hi`, `it`, `pt`, `ja`, `zh`.
- **qwen3**: Natural language voice description. Example: `"A soft, elegant French female voice"`. Use `--language` for multilingual generation: `en`, `zh`, `ja`, `ko`, `de`, `fr`, `ru`, `pt`, `es`, `it`.
- **csm**: Numeric speaker id (csm-1b is English-only). Example: `0`. Optional `--clone` + `--ref-text` prepend a reference-voice context turn.
- **chatterbox**: No named voices — voice identity comes from `--clone` (0-shot: reference audio only, no transcript; prepared conditionals are cached under the sound cache and reused across runs keyed by the reference file content). Without one, the model default voice is used. `--language` defaults to `fr`; supports 23 `language_id`s (`fr`, `en`, `de`, `es`, ...). `--exaggeration` controls expressivity (0.0 flat – 2.0 theatrical). `--ref-text` is unused.

**Examples:**
```bash
# Positional argument
sound speak "Hello world"

# Read from file
sound speak -f long_text.txt

# Pipe input
cat article.txt | sound speak --voice "A calm narrator voice"
fortune | sound speak -e qwen3 -L French
```

### `sound music <PROMPT>`

Generate music from a text prompt. PROMPT describes the music (style, instruments, mood, tempo); lyrics are supplied separately.

| Option | Short | Description |
|--------|-------|-------------|
| `--engine` | `-e` | Music engine: `acemusic` (default), `acestep` or `musicgen` |
| `--duration` | `-d` | Duration in seconds, default per engine (`acestep`: 30, `acemusic`: 180, `musicgen`: 5) |
| `--lyrics` | `-l` | Lyrics to sing, with section tags like `[Verse]` / `[Chorus]` |
| `--lyrics-file` | — | Read lyrics from a file |
| `--instrumental` | `-i` | Force `[Instrumental]` (default when no lyrics are given) |
| `--seed` | `-S` | Random seed for reproducible generation |
| `--output` | `-o` | Output path (default: workdir/music\_\<timestamp\>.wav) |
| `--format` | `-F` | Output format: `json` or `text` |

Engine choice order: `--engine` → `default_music_engine` → `default_engine` (only when it is a music engine) → `acemusic`.

**Examples:**
```bash
sound music "warm lofi piano, dusty vinyl, 80 bpm"
sound music "dark synthwave, analog bass" -d 45 -S 42
sound music "acoustic pop" --lyrics-file lyrics.txt -d 60
sound music "cinematic strings" -i -o intro.wav
sound music "warm jazz piano trio" -e acemusic -d 30
```

### `sound models <download|status> [ENGINE]`

Weights and isolated runtime for engines that ship their own model set. Only `acemusic`
needs this today — `acestep` and `musicgen` still download themselves on first use.

```bash
sound models download acemusic --install   # venv + 8 GB of weights
sound models download acemusic --dry-run   # sizes per folder, nothing downloaded
sound models status acemusic               # venv, version, weights, resolved launch
```

| Option | Description |
|--------|-------------|
| `--precision` | `auto` (default), `int4`, `int8` or `bf16` — which language-model weights to fetch |
| `--source` | `huggingface` (default) or `modelscope` |
| `--models` | Destination folder, persisted to `acemusic.models` |
| `--revision` | Hub revision to download |
| `--with-drafter` | Also fetch the 2.9 GB DSpark draft model (unused by the vLLM setup) |
| `--dry-run` | Print per-folder hub/local sizes, download nothing |
| `--install` | Build the isolated inference environment first (`uv` + the pinned release) |

`status --format json` reports the same information for scripts. Missing weights or a
missing venv are reported with the command that fixes them, never downloaded silently.

### `sound prosody <FILE>`

Analyze the prosody of a speech audio or video file — pitch/intonation, loudness dynamics, pausing/rhythm, and speaking rate — and report a global 0-100 score plus a per-dimension breakdown. Runs fully offline via `librosa` signal analysis (pitch tracking, RMS energy, silence splitting, onset detection); video files have their audio track extracted with `ffmpeg` automatically.

| Option | Short | Description |
|--------|-------|-------------|
| `--output` | `-o` | Also write the full JSON report to this path |
| `--format` | `-F` | Output format: `json`, `text`, or `yaml` |

**Score breakdown:**

| Field | Meaning |
|-------|---------|
| `global_score` | Weighted overall prosody score (0-100) |
| `pitch_score` | Intonation variety, from F0 semitone range (too flat = monotone, too wide = erratic) |
| `energy_score` | Loudness dynamics, from RMS coefficient of variation |
| `rhythm_score` | Pausing pattern, from ratio of silence to total duration |
| `rate_score` | Speaking pace, from an onset-rate proxy for syllable rate |

**Examples:**
```bash
sound prosody interview.wav
sound prosody talk.mp4 --format json -o report.json
```

### `sound charisma <FILE>`

Estimate the vocal charisma of a speech audio or video file: a 0-100 score combining prosody & acoustic dynamism (70%), voice quality (20%), and expressiveness/engagement (10%), per the weighting used in vocal-charisma research (Niebuhr, Signorello, Rodero et al.). Reuses the same `sound prosody` signal analysis for pitch/energy/rhythm/rate, and adds intonation dynamism (rate of pitch direction reversals) and voice-quality proxies (spectral resonance, harmonic-vs-percussive clarity, F0/RMS perturbation as jitter/shimmer proxies). Fully offline, no new dependency beyond `librosa`.

**Important limitation:** the voice-quality subscores (`hnr_score`, `stability_score`) are *proxies* computed from frame-level signal analysis, not clinical Praat-style pitch-period jitter/shimmer/HNR measurements (that would require the `parselmouth` library, not installed here). `percentile_estimate` is a rough illustrative figure assuming charisma scores are normally distributed (mean 50, sd 15) across speakers in general — it is **not** derived from a validated normative dataset or research on media professionals, so treat it as a rough compass, not a citation.

| Option | Short | Description |
|--------|-------|-------------|
| `--output` | `-o` | Also write the full JSON report to this path |
| `--format` | `-F` | Output format: `json`, `text`, or `yaml` |

**Score breakdown:**

| Field | Meaning |
|-------|---------|
| `charisma_score` | Weighted overall score: 70% prosody, 20% voice quality, 10% other |
| `prosody_features_score` | Mean of pitch, energy, rhythm, rate, and intonation subscores |
| `voice_quality_score` | Mean of resonance, harmonic-clarity, and stability subscores |
| `other_score` | Derived expressiveness/engagement composite (intonation + energy + rate) |
| `intonation_score` | Dynamism of pitch contour — rate of rise/fall direction changes |
| `resonance_score` | Spectral centroid as a rough timbre/resonance proxy |
| `hnr_score` | Harmonic-vs-percussive energy ratio as a rough clarity proxy |
| `stability_score` | Mean of jitter and shimmer proxies (frame-level F0/RMS perturbation) |
| `percentile_estimate` | Illustrative percentile only — see limitation note above |
| `notes` | Rule-based strengths/weaknesses derived from the subscores above |

The JSON output also includes the **raw metrics** behind each subscore, useful for direct comparison between recordings rather than just the normalized 0-100 scores: `median_f0_hz`, `semitone_range`, `rms_cv`, `pause_count_per_min`, `estimated_rate_per_sec`, `reversals_per_sec`, `spectral_centroid_hz`, `hnr_proxy_db`, `jitter_proxy`, `shimmer_proxy`.

**Examples:**
```bash
sound charisma interview.wav
sound charisma keynote.mp4 --format json -o report.json
```

### `sound transcribe <FILE>`

Transcribe an audio or video file to text with timestamped segments.

| Option | Short | Description |
|--------|-------|-------------|
| `--output` | `-o` | Also write the transcript to this path |
| `--format` | `-F` | Output format: `json`, `text`, or `srt` (default: `text`) |
| `--language` | `-l` | Language code or `auto` (default: `auto`) |
| `--model` | `-m` | faster-whisper model size for `local`/`modal` (default: `medium`) |
| `--engine` | `-e` | `auto`, `local`, `groq`, `cloudflare`, `modal` (default: `auto`) |
| `--modal` | — | Run faster-whisper on Modal (ignores `--engine`) |

**Engine resolution for `--engine auto`:** Groq if `GROQ_API_KEY` is set, else Cloudflare if `CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_API_TOKEN` are set (env first, `transcribe.cloudflare` config fallback), else local faster-whisper. Modal is never auto — pass `--modal` explicitly.

| Engine | Backend | Credentials |
|--------|---------|-------------|
| `local` | faster-whisper (`pip install 'sound-agent[transcribe]'`) | none |
| `modal` | faster-whisper on Modal remote infra | `modal` setup |
| `groq` | hosted `whisper-large-v3-turbo` (free API) | `GROQ_API_KEY` in env or repo `.env` |
| `cloudflare` | hosted `@cf/openai/whisper-large-v3-turbo` (free API) | `CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_API_TOKEN` in env/`.env` or sound config |

**Examples:**
```bash
sound transcribe interview.wav
sound transcribe talk.mp4 -F srt -o subs.srt
sound transcribe speech.wav -e local -m small
sound transcribe speech.wav --modal --format json
```

## Engines

### NeuTTS Mini 1 (default TTS)
- **Package**: `neutts>=2.0.1,<3.0.0` (core dependency, installed with sound-cli)
- **Model**: `neuphonic/neutts-mini-1` (~80 MB, downloaded on first use)
- **Hardware**: CPU-only, no PyTorch or GPU needed; output is mono at 24 kHz
- **Languages**: English (including `en-GB` reading rules), French, German, Spanish, Portuguese, Italian, Korean, Chinese, Japanese
- **Voices**: 22 built-in voices, or clone from a 5–8 s recording plus its exact transcript (`clone` + `ref_text`, or `--clone` + `--ref-text`). Encoded voices are cached at `~/.cache/fast-market/sound/neutts/`.
- **First run**: accept the terms at [huggingface.co/neuphonic/neutts-mini-1](https://huggingface.co/neuphonic/neutts-mini-1), then authenticate with `hf auth login` (or set `HF_TOKEN`). The model package downloads the weights automatically; Japanese additionally downloads a 107 MB dictionary.
- **Telemetry**: off by default (`neutts.telemetry: false`); set it to `true` to opt in to NeuTTS's anonymous usage counts.
- **Licence**: model weights and voices use the [NeuTTS Open License 1.1](https://huggingface.co/neuphonic/neutts-mini-1/tree/main/LICENSE), not an Apache/MIT licence. Review it before redistributing the model or relying on it commercially.

### Kokoro (TTS)
- **Package**: `kokoro>=0.9`
- **Model**: `hexgrad/Kokoro-82M` (auto-downloaded on first use)
- **Voices**: Weighted mixing across 9 languages (voice prefix = lang code: `am_*`, `bf_*`, `ef_*`, `ff_*`, …)
- **Default voice**: `am_michael*0.7 + am_fenrir*0.3`
- **Languages**: American English (`en`), British English (`en-gb`), Spanish (`es`), French (`fr`), Hindi (`hi`), Italian (`it`), Portuguese (`pt`), Japanese (`ja`), Mandarin Chinese (`zh`)
- **Hardware**: Works on CPU, faster on GPU
- **Install**: `pip install sound-agent[kokoro]`

### Qwen3-TTS (Dual Model)
- **Package**: `qwen-tts>=0.1`
- **Models**:
  - `Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign` — voice design from description
  - `Qwen/Qwen3-TTS-12Hz-1.7B-Base` — stable voice cloning
- **Workflow**: VoiceDesign creates a reference → Base model clones it for every TTS → same voice every time
- **Voices**: Natural language voice descriptions (design any voice)
- **Cloning**: Optional `clone` config key pointing to a `.wav` file, with optional `ref_text` transcript
- **Reference cache**: `~/.cache/fast-market/sound/ref_voices/{voice_hash}.wav`
- **Languages**: Chinese, English, Japanese, Korean, German, French, Russian, Portuguese, Spanish, Italian
- **Hardware**: GPU recommended (2 × 1.7B param models)
- **Install**: `pip install sound-agent[qwen3]`

### ACE-Step 1.5 (default music engine)
- **Package**: `diffusers` with `AceStepPipeline` (plus `transformers`, `accelerate` for offloading, `bitsandbytes` for low-VRAM quantization)
- **Model**: `ACE-Step/acestep-v15-xl-turbo-diffusers` (auto-downloaded on first use, ~11 GB)
- **Generation**: full songs with vocals and lyrics, 48 kHz stereo, 10 s to 10 min
- **Lyrics**: 50+ languages via `--lyrics` / `--lyrics-file`; `[Instrumental]` by default
- **Prompt**: describes style, instruments, mood, tempo — it does not replace the lyrics
- **Runs in-process**: no server and no separate binary; the pipeline wraps the DiT half of ACE-Step 1.5 (text encoder + condition encoder + DiT + VAE)
- **Hardware**: `quantization: auto` loads the 5B DiT in nf4 (~3 GB) when `bitsandbytes` is installed, which is what fits 8 GB cards; without it, `cpu_offload: auto` falls back to sequential layer offload on GPUs below 16 GB and whole-model offload above. Quantized loading and offload are mutually exclusive.
- **Install**: `pip install sound-agent[acestep]` (+ `pip install bitsandbytes` for quantization)
- **Checkpoint variants**: point `acestep.model` at another Diffusers checkpoint (e.g. `ACE-Step/acestep-v15-base-diffusers`), adjusting `num_inference_steps`/`guidance_scale`

### MusicGen
- **Package**: `transformers` (included in base deps)
- **Model**: `facebook/musicgen-medium` (auto-downloaded on first use)
- **Generation**: Text-to-music with duration control
- **Hardware**: GPU recommended
- **Install**: `pip install sound-agent[musicgen]`

### ACE Music v1 Flash
- **Upstream**: [ACE-Music/ACE-Music-V1-Flash](https://github.com/ACE-Music/ACE-Music-V1-Flash) — a looped Qwen3.5-2B language model writes music tokens, a 2B DiT and a convolutional decoder turn them into 48 kHz stereo audio
- **Model**: `ACE-Music/ACE-Music-V1-Flash` on Hugging Face (INT4 LM + DiT + decoder ≈ 8 GB; the whole repository is ~26 GB)
- **Generation**: whole songs with vocals and lyrics; instrumental when no lyrics are given
- **Duration is a hint**: the model plans the arrangement itself, so `--duration 12` can come back as a 45 s song (a measured run: 87 s of model loading, then 129 s of generation). The CLI's `duration_secs` reports the file's real length — trust that, not the request
- **Not in-process**: needs `torch>=2.14`, `transformers>=5.20`, CUDA vLLM and Python ≥3.12, none of which fit this environment. `sound` runs `python -m acemusic.generate` in an isolated venv (`~/.venvs/fast-market-acemusic`) and reads the session's `music.wav`, so the two stacks never share a `site-packages`.
- **Setup**: `sound models download acemusic --install` (clones the pinned `v0.1.2` source, runs `uv sync --locked` for the venv, then downloads the weights). Drop `--install` to only fetch weights into an environment you manage yourself via `acemusic.python`.
- **Inspect**: `sound models status acemusic` reports the venv, the installed version, the weights and the resolved launch (`precision`, `staged`, `lm_backend`)
- **Hardware**: an 8 GB card is the documented floor — `precision: auto` selects the INT4 LM there and `staged: auto` unloads it before the audio models start (one model set in memory, no streaming overlap). Expect minutes per song, not seconds.
- **Licence**: the code is Apache-2.0; the **weights** are under the ACE Music v1 Flash Community License — check it before commercial use
- **Failures are loud**: a missing venv or model directory names the exact `sound models download` command to run
- **Troubleshooting**: every run keeps its logs in `<sessions>/<id>/logs/`. vLLM failing with `Free memory on device cuda:0 (...) is less than desired GPU memory utilization` means another process holds the card — free it, or shrink vLLM's share through `acemusic.extra: ["--gpu-memory-utilization", "0.2"]` (the 8 GB staged path needs most of the card for the DiT anyway). `GLIBCXX_3.4.32 not found` while a flashinfer `.so` loads means the venv was built on a conda interpreter: rerun `sound models download acemusic --install` (it rebuilds the venv when the recorded interpreter changed) or set `acemusic.build_python`.

## Shell Completion

Shell completion (tab-completing engines, options, flags) is supported via Click's native completion.

```bash
# Show completion script for your shell
sound --show-completion

# Install (add to ~/.bashrc / ~/.zshrc / ~/.config/fish/config.fish)
sound --install-completion
```

Alternatively, manually add to your shell rc:

```bash
# bash
eval "$(_SOUND_COMPLETE=bash_source sound)"

# zsh
eval "$(_SOUND_COMPLETE=zsh_source sound)"

# fish
_SOUND_COMPLETE=fish_source sound | source
```

After installation, restart your shell or source the rc file. Options like `--engine` will tab-complete available engine names.

## Voice Mixing (Kokoro)

Kokoro supports weighted voice mixing by averaging voice embeddings. The syntax is:

```bash
# Single voice
sound speak "hello" --voice "am_michael"

# Equal mix (unweighted)
sound speak "hello" --voice "am_michael,am_fenrir"

# Weighted mix (70% Michael, 30% Fenrir)
sound speak "hello" --voice "am_michael*0.7,am_fenrir*0.3"
```

Weights are normalized so they always sum to 1.0. If some voices have weights and others don't, unweighted voices get equal share of the remaining weight.

## Project Structure

```
sound-cli/
├── sound_entry/           # CLI entry point (NOT cli/!)
│   └── __init__.py        # Imports main from cli.main
├── core/                  # Core logic (models, config)
├── plugins/               # Engine plugins
│   ├── base.py            # TTSPlugin + MusicGenPlugin ABCs
│   ├── kokoro/            # Kokoro TTS engine
│   ├── qwen3/             # Qwen3-TTS voice design engine
│   ├── acestep/           # ACE-Step 1.5 music engine (diffusers)
│   ├── acemusic/          # ACE Music v1 Flash music engine (isolated venv, subprocess)
│   └── musicgen/          # MusicGen music engine
├── commands/              # CLI commands
│   ├── base.py            # CommandManifest
│   ├── helpers.py         # build_engine()
│   ├── speak/             # sound speak command
│   ├── music/             # sound music command
│   ├── models/            # sound models command (weights + isolated runtime)
│   ├── prosody/           # sound prosody command (analysis.py + register.py)
│   ├── charisma/          # sound charisma command (analysis.py + register.py)
│   ├── segment/           # sound segment command (transcribe + scene cutting)
│   ├── transcribe/        # sound transcribe command (analysis.py + register.py)
│   └── scoring.py         # shared target_band_score()/inverse_band_score() curves
└── common/                # Symlink to shared utilities
```

## Dependencies

### Core
- `click>=8.1` - CLI framework
- `pyyaml>=6.0` - config loading
- `soundfile>=0.12` - audio file I/O
- `torch>=2.0` - tensor operations
- `librosa>=0.10` - prosody/charisma analysis (pitch, energy, rhythm, voice quality)
- `ffmpeg` (system binary) - audio extraction from video for `sound prosody` / `sound charisma` / `sound transcribe`

### Optional Engines
- `kokoro>=0.9` - Kokoro TTS (lightweight)
- `qwen-tts>=0.1` - Qwen3-TTS VoiceDesign
- `diffusers` + `transformers` + `accelerate` - ACE-Step 1.5 music generation (`acestep` extra)
- `huggingface_hub` - ACE Music weight downloads (`acemusic` extra)
- `uv` + `git` (system binaries) - build the ACE Music inference environment (`sound models download acemusic --install`)
- `transformers` - MusicGen
- `transcribe` extra (`faster-whisper`, `requests`, `python-dotenv`) - local faster-whisper + Groq (`whisper-large-v3-turbo`, needs `GROQ_API_KEY`) + Cloudflare (`@cf/openai/whisper-large-v3-turbo`, needs `CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_API_TOKEN`)

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest tests/

# Run tests with coverage
pytest --cov=sound-cli tests/
```
