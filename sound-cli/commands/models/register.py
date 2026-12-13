from __future__ import annotations

import json
import sys
from pathlib import Path

import click
import yaml

from commands.base import CommandManifest
from commands.models.acemusic import (
    download_folders,
    download_folders_to,
    endpoint_for,
    environment_status,
    folder_size,
    human_size,
    install_environment,
    remote_folder_sizes,
    repo_for,
)
from common.core.paths import get_tool_config
from common.core.yaml_utils import dump_yaml
from core.config import load_sound_config
from plugins.acemusic.plugin import (
    default_venv_dir,
    missing_model_dirs,
    models_dir,
    resolve_build_python,
)

ENGINES = ["acemusic"]


def _with_overrides(config: dict, *, precision: str, models: str | None) -> dict:
    section = dict(config.get("acemusic") or {})
    if models:
        section["models"] = str(Path(models).expanduser())
    if precision != "auto":
        section["precision"] = precision
    return {**config, "acemusic": section}


def _save_acemusic_config(updates: dict) -> Path:
    """Persist only the keys given, leaving the rest of the tool config alone."""
    path = get_tool_config("sound")
    data: dict = {}
    if path.exists():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    section = data.get("acemusic")
    if not isinstance(section, dict):
        section = {}
    section.update(updates)
    data["acemusic"] = section
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_yaml(data, sort_keys=False), encoding="utf-8")
    return path


def _target_venv(config: dict) -> Path:
    configured = (config.get("acemusic") or {}).get("python")
    if configured:
        return Path(configured).expanduser().parent.parent
    return default_venv_dir()


def register(plugin_manifests: dict) -> CommandManifest:

    @click.group("models")
    def models_cmd():
        """Download and inspect models for engines that ship their own runtime."""

    @models_cmd.command("download")
    @click.argument(
        "engine", required=False, default="acemusic", type=click.Choice(ENGINES)
    )
    @click.option(
        "--precision",
        type=click.Choice(["auto", "int4", "int8", "bf16"]),
        default="auto",
        help="Language-model weights (default: auto, INT4 below 12 GB of VRAM)",
    )
    @click.option(
        "--source",
        type=click.Choice(["huggingface", "modelscope"]),
        default="huggingface",
        help="Hub to download from",
    )
    @click.option(
        "--models",
        "models_option",
        type=click.Path(file_okay=False),
        default=None,
        help="Destination folder (default: acemusic.models, else the sound cache)",
    )
    @click.option("--revision", default=None, help="Hub revision to download")
    @click.option(
        "--with-drafter",
        is_flag=True,
        default=False,
        help="Also fetch the 2.9 GB DSpark draft model (unused by the vLLM setup)",
    )
    @click.option("--dry-run", "dry_run", is_flag=True, default=False, help="Report sizes, download nothing")
    @click.option(
        "--install",
        "install_flag",
        is_flag=True,
        default=False,
        help="Build the isolated inference environment first (uv + the pinned release)",
    )
    @click.pass_context
    def download_cmd(
        ctx, engine, precision, source, models_option, revision, with_drafter,
        dry_run, install_flag,
    ):
        """Download the weights an engine loads."""
        config = _with_overrides(load_sound_config(), precision=precision, models=models_option)
        verbose = bool(ctx.obj.get("verbose")) if ctx.obj else False

        if dry_run and install_flag:
            click.echo("Dry run: the environment install is skipped.")

        try:
            if install_flag and not dry_run:
                python = install_environment(config, _target_venv(config), verbose=verbose)
                click.echo(f"Inference environment ready: {python}")
                # The installed environment decides the runtime, not the config's guess:
                # the Linux extra brings vLLM, everything else falls back to Transformers.
                backend = "vllm" if sys.platform.startswith("linux") else "transformers"
                updates = {
                    "python": str(python),
                    "build_python": str(resolve_build_python(config)),
                    "lm_backend": backend,
                }
                if models_option:
                    updates["models"] = str(models_dir(config))
                if precision != "auto":
                    updates["precision"] = precision
                path = _save_acemusic_config(updates)
                click.echo(f"Config updated: {path}")
                config = _with_overrides(
                    config, precision=precision, models=models_option
                )
                config["acemusic"]["python"] = str(python)
                config["acemusic"]["lm_backend"] = backend

            folders = download_folders(config, with_drafter=with_drafter)
            destination = models_dir(config)
            repo = repo_for(source)
            endpoint = endpoint_for(source)

            if dry_run:
                remote = remote_folder_sizes(repo, folders, endpoint)
                click.echo(f"Repository:  {repo}")
                click.echo(f"Destination: {destination}")
                total_remote = total_local = 0
                for folder in folders:
                    local = folder_size(destination / folder)
                    missing = max(remote.get(folder, 0) - local, 0)
                    total_remote += remote.get(folder, 0)
                    total_local += local
                    click.echo(
                        f"  {folder:<10} hub {human_size(remote.get(folder, 0)):>10}"
                        f"  local {human_size(local):>10}"
                        f"  to fetch {human_size(missing):>10}"
                    )
                click.echo(
                    f"Total: {human_size(total_remote)} on the hub, "
                    f"{human_size(total_local)} already here, "
                    f"{human_size(max(total_remote - total_local, 0))} to fetch"
                )
                return

            click.echo(f"Downloading {', '.join(folders)} from {repo}")
            click.echo(f"Destination: {destination}")
            download_folders_to(
                repo,
                folders,
                destination,
                endpoint=endpoint,
                revision=revision,
            )

            for folder in folders:
                click.echo(f"  {folder:<10} {human_size(folder_size(destination / folder)):>10}")
            click.echo(f"Models ready in {destination}")

            updates = {}
            if models_option:
                updates["models"] = str(destination)
            if precision != "auto":
                updates["precision"] = precision
            if updates:
                path = _save_acemusic_config(updates)
                click.echo(f"Config updated: {path}")

            click.echo(
                'Try it: sound music "warm jazz piano trio" -d 30 -e acemusic'
            )

        except Exception as exc:
            click.echo(f"Error: {exc}", err=True)
            if verbose:
                import traceback

                traceback.print_exc()
            ctx.exit(1)

    @models_cmd.command("status")
    @click.argument(
        "engine", required=False, default="acemusic", type=click.Choice(ENGINES)
    )
    @click.option(
        "--format", "-F", "fmt", type=click.Choice(["text", "json"]), default="text"
    )
    @click.pass_context
    def status_cmd(ctx, engine, fmt):
        """Report the environment, the weights and the resolved launch settings."""
        config = load_sound_config()
        try:
            report = environment_status(config)
            missing = missing_model_dirs(config)
        except Exception as exc:
            click.echo(f"Error: {exc}", err=True)
            ctx.exit(1)

        report["missing"] = [str(path) for path in missing]

        if fmt == "json":
            click.echo(json.dumps(report, indent=2))
            return

        python_state = "" if report["python_exists"] else "  (missing)"
        click.echo(f"Python      {report['python']}{python_state}")
        click.echo(f"Version     {report['version'] or '-'}")
        click.echo(f"Runtime     {report['lm_backend']} ({report['vllm'] or 'no vllm package'})")
        click.echo(f"Launch      precision={report['precision']} staged={report['staged']}")
        click.echo(f"LM folder   {report.get('lm_dir', '-')}")
        click.echo(f"Models      {report['models']}  {human_size(sum(report['folders'].values()))}")
        for name, size in report["folders"].items():
            click.echo(f"  {name:<10} {human_size(size):>10}")
        if missing:
            click.echo("Missing     " + ", ".join(str(path) for path in missing))
            click.echo("            run: sound models download acemusic")
        else:
            click.echo("Missing     nothing")
        click.echo(f"Sessions    {report['sessions']}  {human_size(report['sessions_size'])}")
        if report.get("error"):
            click.echo(f"Config      {report['error']}")

    return CommandManifest(name="models", click_command=models_cmd)
