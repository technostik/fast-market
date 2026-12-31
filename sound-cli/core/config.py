from __future__ import annotations

from common.core.config import load_tool_config


def _default_config() -> dict:
    """Return the built-in sound configuration defaults."""
    return {
        "default_engine": "neutts",
        "default_music_engine": "acemusic",
        "neutts": {
            "model": "neuphonic/neutts-mini-1",
            "language": "en",
            "voice": None,
            "seed": None,
            "n_threads": 0,
            "telemetry": False,
            "revision": None,
            "clone": None,
            "ref_text": None,
        },
        "kokoro": {
            "voice": "am_michael*0.7,am_fenrir*0.3",
            "speed": 1.0,
            "language": "en",
        },
        "qwen3": {
            "voice": "A warm, friendly male voice with a professional tone",
            "language": "en",
            "voice_design_model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
            "base_model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
            "clone": None,
            "ref_text": None,
        },
        "csm": {
            "model": "sesame/csm-1b",
            "voice": "0",
            "language": "en",
            "exaggeration": 0.5,
            "device": "auto",
            "dtype": "auto",
            "clone": None,
            "ref_text": None,
        },
        "chatterbox": {
            "language": "fr",
            "exaggeration": 0.5,
            "cfg_weight": 0.5,
            "temperature": 0.8,
            "device": "auto",
            "clone": None,
        },
        "acestep": {
            "model": "ACE-Step/acestep-v15-xl-turbo-diffusers",
            "duration": 30.0,
            "lyrics": "[Instrumental]",
            "vocal_language": "en",
            "num_inference_steps": 8,
            "guidance_scale": 1.0,
            "shift": 3.0,
            "dtype": "bfloat16",
            "device": "cuda",
            "quantization": "auto",
            "cpu_offload": "auto",
            "vae_tiling": True,
            "attention_backend": None,
        },
        "musicgen": {
            "model": "facebook/musicgen-medium",
            "duration": 5.0,
        },
        "acemusic": {
            "python": None,
            "build_python": None,
            "models": None,
            "sessions": None,
            "precision": "auto",
            "lm_backend": "vllm",
            "staged": "auto",
            "duration": 180.0,
            "timeout": 1800,
            "keep_sessions": True,
            "extra": [],
        },
        "transcribe": {
            "model": "medium",
            "language": "auto",
            "cloudflare": {
                "account_id": None,
                "api_token": None,
                "model": "@cf/openai/whisper-large-v3-turbo",
            },
            "tinyasr": {
                "binary": None,
                "model_dir": None,
                "beam": 4,
                "threads": None,
                "para": False,
            },
        },
        "output_format": "wav",
    }


def load_sound_config(path: str | None = None) -> dict:
    """Load sound configuration with defaults."""
    raw = load_tool_config("sound", path)

    merged = _default_config()
    merged.update(raw)
    return merged


def get_default_config() -> dict:
    """Return default config dict for setup wizard."""
    return _default_config()
