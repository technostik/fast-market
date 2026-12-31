import modal
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TINYASR_HF = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models"
_TINYASR_MODELS_DIR = "/root/.cache/fast-market/stt/tinyasr/models"

APP_NAME = "fast-market"

app = modal.App(APP_NAME)


def _download_whisper_model():
    """Runs during image build — bakes faster-whisper weights into the image cache."""
    from faster_whisper import WhisperModel

    WhisperModel("medium", device="cpu", compute_type="int8")


base_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg", "build-essential", "curl", "ca-certificates", "git")
    .pip_install(
        "faster-whisper>=1.0",
        "librosa>=0.10",
        "numpy>=1.24",
        "soundfile>=0.12",
    )
    .run_function(_download_whisper_model)
    .run_commands(
        "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal",
        "mkdir -p /opt/tinyasr-run/src",
    )
    .add_local_file(str(_REPO_ROOT / "tools" / "tinyasr-run" / "Cargo.toml"), "/opt/tinyasr-run/Cargo.toml")
    .add_local_file(str(_REPO_ROOT / "tools" / "tinyasr-run" / "src" / "main.rs"), "/opt/tinyasr-run/src/main.rs")
    .run_commands(
        "BASH_ENV=/dev/null bash -lc 'source $HOME/.cargo/env && mkdir -p /opt/tinyasr-run/vendor && git clone --filter=blob:none --no-checkout https://github.com/dkaraush/tinyasr /opt/tinyasr-run/vendor/tinyasr && git -C /opt/tinyasr-run/vendor/tinyasr sparse-checkout init --cone && git -C /opt/tinyasr-run/vendor/tinyasr sparse-checkout set src include && git -C /opt/tinyasr-run/vendor/tinyasr checkout c2e03f26442ab2e4b9e14c3919a85eede2f86d84 && cd /opt/tinyasr-run && cargo build --release && install -m 0755 target/release/tinyasr-run /usr/local/bin/tinyasr-run'",
        f"mkdir -p {_TINYASR_MODELS_DIR}",
        f"curl -fsSL {_TINYASR_HF}/silero_vad.onnx.gz | gzip -dc > {_TINYASR_MODELS_DIR}/silero_vad.onnx",
        f"curl -fsSL {_TINYASR_HF}/tinylid.bin.gz | gzip -dc > {_TINYASR_MODELS_DIR}/tinylid.bin",
        f"curl -fsSL {_TINYASR_HF}/fr-de.tzf.gz | gzip -dc > {_TINYASR_MODELS_DIR}/fr-de.tzf",
        f"curl -fsSL {_TINYASR_HF}/en-es-it-pt.tzf.gz | gzip -dc > {_TINYASR_MODELS_DIR}/en-es-it-pt.tzf",
    )
)


import os
import signal
from typing import Any

_active_function_call = None


def _install_cancel_handler() -> None:
    """Install a SIGTERM/SIGINT handler that cancels the in-flight Modal
    function call. Lets an external stop (e.g. webux Short Publish sending
    SIGTERM to the sound CLI) interrupt a remote Modal job instead of leaving
    it orphaned."""
    def _handler(signum, _frame):
        global _active_function_call
        if _active_function_call is not None:
            try:
                _active_function_call.cancel()
            except Exception:
                pass
        # Restore the default disposition and re-raise so the process exits.
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    try:
        signal.signal(signal.SIGTERM, _handler)
        signal.signal(signal.SIGINT, _handler)
    except ValueError:
        # signal only works in the main thread
        pass


def spawn_and_get(func, *args, **kwargs) -> Any:
    """Spawn a Modal function call and block for its result, registering it so
    a SIGTERM/SIGINT can cancel the remote call."""
    global _active_function_call
    _install_cancel_handler()
    call = func.spawn(*args, **kwargs)
    _active_function_call = call
    try:
        return call.get()
    finally:
        _active_function_call = None

