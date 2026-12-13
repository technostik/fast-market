"""Model download and environment setup for engines that need their own runtime.

Only ACE Music lives here: it is the one engine sound-agent cannot run in-process,
so its weights and its isolated inference environment are fetched explicitly
instead of on first use. ``acestep`` and ``musicgen`` still download themselves
through ``diffusers``/``transformers`` when a song is generated.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from plugins.acemusic.plugin import (
    LM_FOLDERS,
    REPO_URL,
    RELEASE_TAG,
    default_venv_dir,
    models_dir,
    resolve_build_python,
    resolve_lm_backend,
    resolve_precision,
    sessions_dir,
    source_dir,
    venv_python,
)

MODEL_REPO = "ACE-Music/ACE-Music-V1-Flash"
MODEL_REPO_MODELSCOPE = "ACEMusic/ACE-Music-V1-Flash"
MODELSCOPE_DOMAIN = "https://www.modelscope.cn"


def repo_for(source: str) -> str:
    """Model repository on the chosen hub."""
    if source == "modelscope":
        return os.environ.get("ACEMUSIC_MODEL_REPOSITORY") or MODEL_REPO_MODELSCOPE
    return os.environ.get("ACEMUSIC_MODEL_REPOSITORY") or MODEL_REPO


def endpoint_for(source: str) -> str | None:
    """Hub endpoint override, or ``None`` for the library's own default."""
    if source == "modelscope":
        return (
            os.environ.get("MODELSCOPE_DOMAIN")
            or os.environ.get("HF_ENDPOINT")
            or MODELSCOPE_DOMAIN
        )
    return os.environ.get("HF_ENDPOINT") or None


def download_folders(
    config: dict, *, with_drafter: bool = False
) -> list[str]:
    """Folders to fetch, named as the published repository names them.

    The language model follows the precision (``lm-int4``/``lm-int8``/``lm``);
    the Transformers baseline always reads the BF16 ``lm``. ``drafter`` is the
    DSpark draft model, which the vLLM configuration does not use — 2.9 GB for
    nothing unless drafting is enabled on the service side.
    """
    if resolve_lm_backend(config) == "transformers":
        lm = LM_FOLDERS["bf16"]
    else:
        lm = LM_FOLDERS[resolve_precision(config)]

    folders = [lm, "dit", "decoder"]
    if with_drafter:
        folders.append("drafter")
    return folders


def folder_size(path: Path) -> int:
    """Bytes of every file below ``path``."""
    if not path.exists():
        return 0
    total = 0
    for entry in path.rglob("*"):
        try:
            if entry.is_file():
                total += entry.stat().st_size
        except OSError:
            continue
    return total


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def _require_hub():
    try:
        import huggingface_hub  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "models: huggingface_hub is required to download ACE Music. "
            "Install with: pip install 'sound-agent[acemusic]'"
        ) from exc
    return huggingface_hub


def remote_folder_sizes(repo: str, folders: list[str], endpoint: str | None) -> dict[str, int]:
    """Bytes held by each folder on the hub."""
    hug = _require_hub()
    api = hug.HfApi(endpoint=endpoint) if endpoint else hug.HfApi()

    sizes = {folder: 0 for folder in folders}
    for entry in api.list_repo_tree(repo, recursive=True):
        path = getattr(entry, "path", "")
        top = path.split("/", 1)[0]
        if top not in sizes:
            continue
        size = getattr(entry, "size", None)
        if size:
            sizes[top] += int(size)
    return sizes


def download_folders_to(
    repo: str,
    folders: list[str],
    destination: Path,
    endpoint: str | None = None,
    revision: str | None = None,
) -> None:
    """Fetch the chosen folders into ``destination``, keeping the published names."""
    hug = _require_hub()

    destination.mkdir(parents=True, exist_ok=True)
    for folder in folders:
        hug.snapshot_download(
            repo_id=repo,
            allow_patterns=[f"{folder}/*"],
            local_dir=str(destination),
            endpoint=endpoint,
            revision=revision,
        )


def _venv_home(venv: Path) -> str | None:
    """The ``home`` recorded in ``pyvenv.cfg``: which interpreter built this venv."""
    cfg = venv / "pyvenv.cfg"
    if not cfg.is_file():
        return None
    for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "home":
            return value.strip()
    return None


def ensure_venv_interpreter(target_venv: Path, python: Path) -> None:
    """Drop a venv built from another interpreter so it is rebuilt cleanly.

    ``uv sync`` would otherwise keep a conda-built venv, whose bundled
    ``libstdc++`` breaks the CUDA kernels at load time.
    """
    home = _venv_home(target_venv)
    if home is None:
        return
    if Path(home).expanduser().resolve() == python.resolve().parent:
        return
    shutil.rmtree(target_venv)


def install_environment(
    config: dict, target_venv: Path, *, verbose: bool = False
) -> Path:
    """Build the isolated inference environment from the pinned release.

    Clones the tag once, then lets ``uv`` install the project's own locked
    resolution: ``--locked`` matters here because ACE Music needs
    ``transformers>=5.20`` beside vLLM, and a fresh resolve can pick a
    combination upstream never tested.
    """
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError(
            "models: uv is required to build the ACE Music environment "
            "(install it from https://docs.astral.sh/uv/)"
        )
    if not shutil.which("git"):
        raise RuntimeError("models: git is required to clone the ACE Music source")

    src = source_dir()
    if not (src / "uv.lock").is_file():
        if src.exists():
            shutil.rmtree(src)
        src.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", RELEASE_TAG, REPO_URL, str(src)],
            check=True,
        )

    python = resolve_build_python(config)
    ensure_venv_interpreter(target_venv, python)

    extras = ["--extra", "pytorch"]
    if sys.platform.startswith("linux"):
        extras += ["--extra", "vllm"]
    elif sys.platform == "darwin" and platform.machine() == "arm64":
        extras = ["--extra", "mlx"]

    env = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(target_venv))
    command = [
        uv,
        "sync",
        "--locked",
        "--no-dev",
        "--python",
        str(python),
        *extras,
    ]
    if verbose:
        print("models: " + " ".join(command), file=sys.stderr, flush=True)
    subprocess.run(command, cwd=src, env=env, check=True)

    python = venv_python(target_venv)
    check = subprocess.run(
        [str(python), "-c", "import acemusic, sys; print(sys.version.split()[0])"],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if check.returncode != 0:
        tail = (check.stderr or check.stdout or "").strip().splitlines()[-15:]
        raise RuntimeError(
            "models: the environment was installed but cannot import acemusic\n"
            + "\n".join(tail)
        )
    return python


def environment_status(config: dict) -> dict:
    """What ``sound models status`` reports, without downloading anything."""
    python = venv_python(default_venv_dir())
    configured = config.get("acemusic", {}).get("python")
    if configured:
        python = Path(configured).expanduser()

    report: dict = {
        "python": str(python),
        "python_exists": python.is_file(),
        "version": None,
        "vllm": None,
    }
    if report["python_exists"]:
        try:
            probe = subprocess.run(
                [
                    str(python),
                    "-c",
                    "import importlib.metadata as m, importlib.util as u;"
                    "print(m.version('acemusic'));"
                    "print('vllm' if u.find_spec('vllm') else 'none')",
                ],
                capture_output=True,
                text=True,
                timeout=300,
            )
        except (OSError, subprocess.SubprocessError):
            probe = None
        lines = (probe.stdout or "").strip().splitlines() if probe else []
        if probe is not None and probe.returncode == 0 and len(lines) >= 2:
            report["version"], report["vllm"] = lines[0], lines[1]

    root = models_dir(config)
    folders = {}
    if root.exists():
        for entry in sorted(root.iterdir()):
            if entry.is_dir() and entry.name in {
                *LM_FOLDERS.values(),
                "dit",
                "decoder",
                "drafter",
            }:
                folders[entry.name] = folder_size(entry)
    report["models"] = str(root)
    report["folders"] = folders
    report["sessions"] = str(sessions_dir(config))
    report["sessions_size"] = folder_size(sessions_dir(config))
    report["lm_backend"] = config.get("acemusic", {}).get("lm_backend", "vllm")
    report["precision"] = None
    report["staged"] = None
    try:
        from plugins.acemusic.plugin import resolve_lm_dir, resolve_staged

        report["precision"] = resolve_precision(config)
        report["staged"] = resolve_staged(config)
        report["lm_dir"] = str(resolve_lm_dir(config))
    except (ValueError, RuntimeError) as exc:
        report["error"] = str(exc)
    return report
