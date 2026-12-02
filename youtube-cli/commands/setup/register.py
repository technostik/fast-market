from __future__ import annotations

import shutil
from pathlib import Path

import click

from commands.base import CommandManifest
from common.core.paths import get_youtube_config_path, get_youtube_auth_dir
from common.core.config import load_youtube_config, save_youtube_config
from common.youtube.auth import YouTubeOAuth, SCOPE_FULL
from common.youtube.channel_list import (
    load_channel_list_file,
    save_channel_list_file,
    ChannelListFile,
)


def _ask(prompt: str, default: str = "") -> str:
    if default:
        prompt = f"{prompt} [{default}]"
    value = input(f"{prompt}: ").strip()
    return value if value else default


def register(plugin_manifests: dict) -> CommandManifest:
    @click.group("setup", invoke_without_command=True)
    @click.pass_context
    def setup_group(ctx):
        """Setup and manage YouTube configuration."""
        if ctx.invoked_subcommand is None:
            click.echo("Usage: youtube setup <command>")
            click.echo("")
            click.echo("Commands:")
            click.echo("  edit           Open YouTube config in your default editor")
            click.echo("  show           Display current configuration")
            click.echo("  locate         Show config file locations")
            click.echo("  wizard         Interactive setup wizard")
            click.echo("  reset          Reset config to defaults (backs up existing)")
            click.echo("  refresh-auth   Re-authenticate with full API access")
            click.echo("  cookies        Load YouTube session cookies (lifts download 403)")
            click.echo("  channel-list   Manage channel list file")
            click.echo("")
            click.echo("First time setup:")
            click.echo("  1. youtube setup wizard")
            click.echo("  2. Ensure client_secret.json exists at the configured path")
            click.echo("  3. Run 'youtube search test' to authenticate")

    @setup_group.command("edit")
    def edit_cmd():
        """Open the YouTube config in your default editor."""
        from common.cli.helpers import open_editor

        yt_cfg_path = get_youtube_config_path()
        yt_cfg_path.parent.mkdir(parents=True, exist_ok=True)
        if not yt_cfg_path.exists():
            yt_cfg_path.write_text("# Shared YouTube configuration\nchannel_id: \"\"\n# client_secret_path: ~/.config/fast-market/profiles/<profile>/common/youtube/client_secret.json\nquota_limit: 10000\nvideo_cache_dir: ~/.cache/youtube-videos\n")
        click.echo(f"Opening YouTube config: {yt_cfg_path}")
        open_editor(yt_cfg_path)

    @setup_group.command("show")
    def show_cmd():
        """Display current configuration."""
        yt_cfg_path = get_youtube_config_path()
        if yt_cfg_path.exists():
            click.echo(f"# Shared youtube configuration ({yt_cfg_path}):")
            click.echo(yt_cfg_path.read_text())
        else:
            click.echo("No shared youtube configuration found. Use 'setup wizard' to create.")

        cfg_path = get_tool_config("youtube")
        if cfg_path.exists():
            click.echo(f"\n# Tool config (legacy) ({cfg_path}):")
            click.echo(cfg_path.read_text())

    @setup_group.command("locate")
    def locate_cmd():
        """Show config file locations."""
        cfg_path = get_tool_config("youtube")

        click.echo(f"Shared youtube config: {get_youtube_config_path()}")
        if get_youtube_config_path().exists():
            click.echo("  Status: exists")
        else:
            click.echo("  Status: does not exist (use 'setup wizard' to create)")

        channel_list_path = get_youtube_channel_list_path()
        click.echo(f"Channel list file: {channel_list_path}")
        if channel_list_path.exists():
            click.echo("  Status: exists")
        else:
            click.echo("  Status: does not exist (use 'youtube hot add' to create)")

        click.echo(f"Tool config (legacy): {cfg_path}")
        if cfg_path.exists():
            click.echo("  Status: exists")
        else:
            click.echo("  Status: does not exist")

        secret_path = get_youtube_config_path().parent / "client_secret.json"
        click.echo(f"Client secret: {secret_path}")
        if secret_path.exists():
            click.echo("  Status: exists")
        else:
            click.echo("  Status: does not exist")

        token_path = get_youtube_config_path().parent / "token.json"
        click.echo(f"OAuth token: {token_path}")
        if token_path.exists():
            click.echo("  Status: exists (authenticated)")
        else:
            click.echo("  Status: does not exist (run a command to authenticate)")

    @setup_group.command("wizard")
    def wizard_cmd():
        """Interactive setup wizard."""
        yt_cfg_path = get_youtube_config_path()
        existing = load_youtube_config()

        click.echo("=== YouTube Setup Wizard ===")
        click.echo("Press Enter to keep current value. Type a new value to change it.")
        click.echo("")

        # channel_id
        current_channel = existing.get("channel_id", "")
        click.echo("youtube.channel_id (shared across all tools)")
        click.echo(f"  current: {current_channel or '(not set)'}")
        channel_id = _ask("  channel_id", default=current_channel)
        if channel_id and channel_id != current_channel:
            click.echo(f"  → {channel_id}")
        elif not channel_id:
            click.echo("  → unchanged (empty)")
        else:
            click.echo("  → unchanged")

        click.echo("")

        # client_secret_path
        current_secret = existing.get("client_secret_path", str(get_youtube_config_path().parent / "client_secret.json"))
        click.echo("youtube.client_secret_path")
        click.echo(f"  current: {current_secret or '(not set)'}")
        client_secret = _ask("  client_secret_path", default=current_secret)
        if client_secret:
            secret_p = Path(client_secret).expanduser()
            if not secret_p.exists():
                click.echo(f"  Warning: file not found: {secret_p}")
            if client_secret != current_secret:
                click.echo(f"  → {client_secret}")
            else:
                click.echo("  → unchanged")
        else:
            click.echo("  → unchanged")

        click.echo("")

        # quota_limit
        current_quota = existing.get("quota_limit", 10000)
        click.echo("youtube.quota_limit")
        click.echo(f"  current: {current_quota}")
        raw = _ask("  quota_limit", default=str(current_quota))
        try:
            quota_limit = int(raw)
            if quota_limit != current_quota:
                click.echo(f"  → {quota_limit}")
            else:
                click.echo("  → unchanged")
        except ValueError:
            quota_limit = current_quota
            click.echo("  invalid integer, keeping current value")

        click.echo("")

        # channel_list_path
        current_channel_list = existing.get(
            "channel_list_path", str(get_youtube_channel_list_path())
        )
        click.echo("youtube.channel_list_path (shared channel list file)")
        click.echo(f"  current: {current_channel_list or '(not set)'}")
        channel_list_path = _ask("  channel_list_path", default=current_channel_list)
        if channel_list_path and channel_list_path != current_channel_list:
            click.echo(f"  → {channel_list_path}")
        elif not channel_list_path:
            click.echo("  → unchanged (using default)")
        else:
            click.echo("  → unchanged")

        click.echo("")

        # default_thematic
        current_default_thematic = existing.get("default_thematic", "")
        click.echo("youtube.default_thematic (default thematic for hot commands)")
        click.echo(f"  current: {current_default_thematic or '(not set)'}")
        default_thematic = _ask("  default_thematic", default=current_default_thematic)
        if default_thematic and default_thematic != current_default_thematic:
            click.echo(f"  → {default_thematic}")
        elif not default_thematic:
            click.echo("  → unchanged (not set)")
        else:
            click.echo("  → unchanged")

        click.echo("")

        # video_cache_dir
        default_video_cache = str(Path.home() / ".cache" / "youtube-videos")
        current_video_cache = existing.get("video_cache_dir", default_video_cache)
        click.echo("youtube.video_cache_dir (directory to search for cached videos)")
        click.echo(f"  current: {current_video_cache or '(not set)'}")
        video_cache_dir = _ask("  video_cache_dir", default=current_video_cache)
        if video_cache_dir and video_cache_dir != current_video_cache:
            click.echo(f"  → {video_cache_dir}")
        elif not video_cache_dir:
            click.echo("  → unchanged (using default)")
        else:
            click.echo("  → unchanged")

        click.echo("")

        # Save
        new_yt_cfg = {}
        if channel_id:
            new_yt_cfg["channel_id"] = channel_id
        if client_secret:
            new_yt_cfg["client_secret_path"] = client_secret
        new_yt_cfg["quota_limit"] = quota_limit
        if channel_list_path:
            new_yt_cfg["channel_list_path"] = channel_list_path
        if default_thematic:
            new_yt_cfg["default_thematic"] = default_thematic
        if video_cache_dir:
            new_yt_cfg["video_cache_dir"] = video_cache_dir

        save_youtube_config(new_yt_cfg)
        click.echo(f"Saved shared youtube config to {yt_cfg_path}")
        click.echo("")
        click.echo("Next steps:")
        click.echo("  1. Ensure client_secret.json exists at the configured path")
        click.echo("  2. Run 'youtube search test' to authenticate")

    @setup_group.command("reset")
    def reset_cmd():
        """Reset config to defaults (backs up existing)."""
        yt_cfg_path = get_youtube_config_path()
        if yt_cfg_path.exists():
            backup_path = yt_cfg_path.with_name("config.yaml.bak")
            shutil.copy2(str(yt_cfg_path), str(backup_path))
            click.echo(f"Backed up existing shared config to {backup_path}")
        yt_cfg_path.parent.mkdir(parents=True, exist_ok=True)
        yt_cfg_path.write_text("# YouTube shared configuration\nchannel_id: \"\"\nquota_limit: 10000\n# client_secret_path: ~/.config/fast-market/profiles/<profile>/common/youtube/client_secret.json\nvideo_cache_dir: ~/.cache/youtube-videos\n")
        click.echo(f"Reset shared configuration to defaults at {yt_cfg_path}")

    @setup_group.command("refresh-auth")
    @click.option(
        "--profile",
        "-P",
        default=None,
        help="Profile whose YouTube auth to refresh (overrides FASTMARKET_PROFILE).",
    )
    def refresh_auth_cmd(profile: str | None, **kwargs):
        """Re-authenticate with full API access (youtube.force-ssl scope).

        Use this when you get 'insufficientPermissions' errors.
        This deletes the existing token, forces Google to re-show the
        consent screen with full permissions, and re-authenticates.

        If --profile is given, refreshes auth for that profile without
        changing the global/default profile.
        """
        from common.core.profile import resolve_profile, validate_profile_name
        from common.core.paths import get_youtube_config_path, get_youtube_auth_dir
        import yaml

        # Determine the profile to use
        if profile:
            validate_profile_name(profile)
            effective_profile = profile
        else:
            effective_profile = resolve_profile()

        # Get profile-specific YouTube config and auth dir
        yt_cfg_path = get_youtube_config_path(profile=effective_profile)
        auth_dir = get_youtube_auth_dir(profile=effective_profile)

        # Load config from the profile-specific path
        if yt_cfg_path.exists():
            yt_cfg = yaml.safe_load(yt_cfg_path.read_text(encoding="utf-8"))
            yt_cfg = yt_cfg if isinstance(yt_cfg, dict) else {}
        else:
            yt_cfg = {}

        client_secret = yt_cfg.get("client_secret_path")

        # Resolve client secret path respecting profile
        if client_secret:
            client_secret = str(Path(client_secret).expanduser())
        else:
            client_secret = str(auth_dir / "client_secret.json")

        secret_path = Path(client_secret)
        if not secret_path.exists():
            # Fall back to the default location (global/common)
            from common.youtube.auth import get_client_secret_path
            client_secret = get_client_secret_path()
            secret_path = Path(client_secret)
            if not secret_path.exists():
                click.echo(f"Error: client_secret.json not found at {secret_path}")
                click.echo("Run 'youtube setup wizard' to configure it first.")
                raise SystemExit(1)

        click.echo("=== YouTube Auth Refresh ===")
        click.echo(f"Client secret: {secret_path}")
        click.echo("")
        click.echo("This will delete your existing token and re-authenticate.")
        click.echo("The browser will open. You MUST grant ALL requested permissions.")
        click.echo("")

        auth = YouTubeOAuth(client_secret)
        auth.refresh_auth(scopes=[SCOPE_FULL])

        click.echo("")
        click.echo("Authentication refreshed successfully.")
        click.echo("You now have full API access (youtube.force-ssl scope).")

    @setup_group.group("cookies", invoke_without_command=True)
    @click.pass_context
    @click.option(
        "--from-browser",
        "-b",
        "browser",
        default="brave",
        show_default=True,
        help="Browser to read the YouTube session cookies from.",
    )
    @click.option(
        "--manual",
        "-m",
        is_flag=True,
        help="Skip browser extraction; open the cookies file in your editor.",
    )
    def cookies_group(ctx, browser, manual):
        """Manage the yt-dlp cookies file (lifts YouTube's anonymous-download 403).

        With no subcommand, extracts cookies from your logged-in browser
        (default: Brave) straight into the conventional cookies.txt — no export
        plugin, no copy/paste. If extraction fails (browser locked, profile not
        found), falls back to opening the file in your editor with instructions.

        Subcommands:
          show      Show the cookies file path and status
          locate    Show the cookies file path only
        """
        if ctx.invoked_subcommand is not None:
            return

        from common.youtube.auth import get_cookies_path

        dest = get_cookies_path()
        dest.parent.mkdir(parents=True, exist_ok=True)

        if not manual:
            if _extract_cookies_from_browser(browser, dest):
                click.echo(f"Saved YouTube cookies from {browser} to {dest}")
                click.echo("Transfers and enrichment will now download with your session.")
                return
            click.echo(
                f"Could not read cookies from {browser} automatically. "
                f"If {browser} is running, fully quit it and retry "
                f"(browsers lock their cookie DB while open)."
            )
            click.echo("Falling back to manual paste.")

        # Manual fallback: seed the file, show instructions, open editor.
        if not dest.exists():
            dest.write_text(
                "# Netscape HTTP Cookie File\n"
                "# Paste exported YouTube cookies below this line, then save & quit.\n"
                "# Export with the \"Get cookies.txt LOCALLY\" extension (Chrome/Brave).\n",
                encoding="utf-8",
            )
        click.echo("")
        click.echo("Cookie file: " + str(dest))
        click.echo("Get cookies in Netscape format:")
        click.echo(
            "  https://chromewebstore.google.com/detail/"
            "get-cookies-txt-locally/cclelndahbckppfgpfmdgmhncnolffba"
        )
        click.echo("  1. Open youtube.com logged in as your channel")
        click.echo("  2. Export cookies.txt with that extension")
        click.echo("  3. Paste its contents into the file that opens now")
        click.echo("")
        from common.cli.helpers import open_editor

        open_editor(dest)

    @cookies_group.command("show")
    def cookies_show_cmd():
        """Show the cookies file path and whether it exists."""
        from common.youtube.auth import get_cookies_path

        dest = get_cookies_path()
        click.echo(f"Cookies file: {dest}")
        if dest.exists():
            size = dest.stat().st_size
            click.echo(f"  Status: exists ({size} bytes)")
        else:
            click.echo("  Status: does not exist (run 'youtube setup cookies')")

    @cookies_group.command("locate")
    def cookies_locate_cmd():
        """Show the cookies file path only."""
        from common.youtube.auth import get_cookies_path

        click.echo(str(get_cookies_path()))

    # yt-dlp resolves Chromium-based browser cookie DBs relative to
    # ``$XDG_CONFIG_HOME`` (default ``~/.config``). Snap installs (Brave,
    # Chromium) keep their profile under ``~/snap/<pkg>/current/.config``
    # instead, so yt-dlp can't find them. Map each browser to the extra config
    # roots to probe; the first one holding a Cookies DB wins.
    _SNAP_CONFIG_ROOTS = {
        "brave": ("~/snap/brave/current/.config", "~/snap/brave/common/.config"),
        "chromium": ("~/snap/chromium/current/.config",),
    }

    def _browser_config_home(browser: str) -> "Path | None":
        """Return the XDG config root that holds ``browser``'s cookie DB.

        Probes the standard ``~/.config`` first, then snap roots. Returns None
        when no candidate contains a Cookies file (yt-dlp will try its default
        and fail cleanly).
        """
        from pathlib import Path as _P

        rel = {
            "brave": "BraveSoftware/Brave-Browser",
            "chromium": "chromium",
        }.get(browser, browser)

        candidates = [_P("~/.config").expanduser()]
        for raw in _SNAP_CONFIG_ROOTS.get(browser, ()):
            candidates.append(_P(raw).expanduser())

        for base in candidates:
            root = base / rel
            if not root.is_dir():
                continue
            # Any profile dir containing a Cookies DB is good enough.
            if any(child.joinpath("Cookies").exists() for child in root.iterdir()
                   if child.is_dir()):
                return base
        return None

    def _extract_cookies_from_browser(browser: str, dest: Path) -> bool:
        """Load cookies from a browser session and write them to ``dest``.

        Returns True on success. Never raises — any failure returns False so the
        caller can fall back to the manual flow.
        """
        try:
            import yt_dlp
        except ImportError:
            click.echo("yt-dlp not installed; cannot extract cookies.")
            return False

        # Snap browsers live outside ~/.config; point yt-dlp at the right root.
        import os

        prev_xdg = os.environ.get("XDG_CONFIG_HOME")
        config_home = _browser_config_home(browser)
        if config_home is not None:
            os.environ["XDG_CONFIG_HOME"] = str(config_home)
            click.echo(f"  using browser config root: {config_home}")

        opts = {
            "cookiesfrombrowser": (browser,),
            "cookies": str(dest),
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                # Accessing the cookiejar triggers the browser load; save writes
                # the loaded cookies to dest without any network call.
                ydl.cookiejar.save(ignore_discard=True, ignore_expires=True)
        except Exception as exc:
            click.echo(f"  extraction error: {exc}")
            return False
        finally:
            # Restore the caller's environment regardless of outcome.
            if prev_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = prev_xdg
        return dest.exists() and dest.stat().st_size > 0

    @setup_group.group("channel-list", invoke_without_command=True)
    @click.pass_context
    def channel_list_group(ctx):
        """Manage the channel list file.

        Subcommands:
          show           Display channel list file
          locate         Show channel list file path
          set-default    Set the default thematic for hot commands
        """
        if ctx.invoked_subcommand is None:
            click.echo("Usage: youtube setup channel-list <command>")
            click.echo("")
            click.echo("Commands:")
            click.echo("  show           Display channel list file")
            click.echo("  locate         Show channel list file path")
            click.echo("  set-default    Set default thematic for hot commands")
            click.echo("")

    @channel_list_group.command("show")
    @click.option("--format", "-f", "fmt", type=click.Choice(["json", "yaml", "text"]), default="text")
    def channel_list_show_cmd(fmt: str):
        """Display current channel list file."""
        from common.cli.helpers import out
        from common.core.yaml_utils import dump_yaml
        import json

        yt_cfg = load_youtube_config()
        channel_list_path = Path(
            yt_cfg.get("channel_list_path", str(get_youtube_channel_list_path()))
        ).expanduser()

        if not channel_list_path.exists():
            click.echo(f"No channel list file at {channel_list_path}")
            click.echo("Use 'youtube hot add' to create one.")
            return

        channel_list = load_channel_list_file(channel_list_path)

        if fmt == "text":
            click.echo(f"# Channel list file: {channel_list_path}")
            click.echo(f"# Total channels: {len(channel_list.channels)}")
            click.echo(f"# Thematics: {', '.join(channel_list.list_thematic_names()) or 'none'}")
            click.echo("")
            
            # Show thematics
            for thematic in channel_list.thematics:
                click.echo(f"=== {thematic.name} ({len(thematic.channels)} channels) ===")
                for ch_name in thematic.channels:
                    # Resolve channel from global list
                    ch_entry = channel_list.get_channel_by_name(ch_name)
                    if ch_entry:
                        subs = f" ({ch_entry.subscribers:,} subscribers)" if ch_entry.subscribers > 0 else ""
                        click.echo(f"  {ch_entry.title}{subs}")
                        click.echo(f"    Name: {ch_entry.name}")
                        click.echo(f"    ID: {ch_entry.id}")
                    else:
                        click.echo(f"  {ch_name} (not found in channel list)")
                click.echo("")
        else:
            data = channel_list.to_dict()
            if fmt == "json":
                click.echo(json.dumps(data, indent=2, ensure_ascii=False, default=str))
            else:
                click.echo(dump_yaml(data))

    @channel_list_group.command("locate")
    def channel_list_locate_cmd():
        """Show channel list file path."""
        yt_cfg = load_youtube_config()
        channel_list_path = Path(
            yt_cfg.get("channel_list_path", str(get_youtube_channel_list_path()))
        ).expanduser()

        click.echo(f"Channel list file: {channel_list_path}")
        if channel_list_path.exists():
            click.echo("  Status: exists")
        else:
            click.echo("  Status: does not exist")

    @channel_list_group.command("set-default")
    @click.argument("thematic")
    def channel_list_set_default_cmd(thematic: str):
        """Set the default thematic for hot commands."""
        from common.core.config import save_youtube_channel_list_config
        
        save_youtube_channel_list_config(default_thematic=thematic)
        click.echo(f"Default thematic set to: {thematic}")
        click.echo("")
        click.echo("Now you can run:")
        click.echo("  youtube hot fetch-comment   # without specifying a theme")
        click.echo("  youtube hot fetch-video     # without specifying a theme")

    return CommandManifest(
        name="setup",
        click_command=setup_group,
    )
