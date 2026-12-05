"""Shared configuration for the CLI, stdio bridge and worker."""

from __future__ import annotations

import os
from pathlib import Path

PROFILES = ("legacy", "compact", "gateway")
WORKER_COMMANDS = ("run", "install", "status", "start", "stop", "stop-all", "auth-reset", "prune")


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "omnimcp"


def settings() -> dict:
    import tomllib

    try:
        with (config_dir() / "config.toml").open("rb") as stream:
            return tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid OmniMCP config.toml: {exc}") from exc


def setting(env: str, key: str, default=None, *, section: str = ""):
    value = os.environ.get(env)
    if value:
        return value
    data = settings()
    if section:
        data = data.get(section, {})
        if not isinstance(data, dict):
            raise ValueError(f"OmniMCP config.toml [{section}] must be a table.")
    return data.get(key, default)


def profile() -> str:
    value = setting("OMNIMCP_PROFILE", "profile", "legacy")
    if value not in PROFILES:
        raise ValueError("OmniMCP profile must be legacy, compact or gateway.")
    return value


def _path_setting(env: str, key: str, default: Path) -> Path:
    value = setting(env, key, str(default), section="worker")
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"OmniMCP worker.{key} must be a nonempty path.")
    return Path(value).expanduser()


def socket_path() -> Path:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return _path_setting("OMNIMCP_SOCKET", "socket", runtime / "omnimcp-core/worker.sock")


def state_dir() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return _path_setting("OMNIMCP_STATE_DIR", "state_dir", root / "omnimcp")


def browser_command() -> list[str] | None:
    import json
    import shutil

    command = setting("OMNIMCP_BROWSER_COMMAND", "command", section="browser")
    if os.environ.get("OMNIMCP_BROWSER_COMMAND"):
        command = json.loads(command)
    elif command is None:
        try:
            legacy = json.loads((config_dir() / "browser.json").read_text())
        except FileNotFoundError:
            executable = shutil.which("playwright-mcp")
            if not executable:
                return None
            return [executable, "--user-data-dir", str(state_dir() / "browser-profile")]
        if not isinstance(legacy, dict) or "command" not in legacy:
            raise ValueError("browser.json must contain a command argv list.")
        command = legacy["command"]
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
        or not command[0]
    ):
        raise ValueError("Browser command must be a non-empty argv list.")
    return command


def debug_endpoint() -> str:
    value = setting("OMNIMCP_BROWSER_DEBUG_ENDPOINT", "debug_endpoint", "", section="browser")
    if not isinstance(value, str):
        raise ValueError("OmniMCP browser.debug_endpoint must be a URL.")
    return value


def backup_browser_config() -> Path | None:
    """Preserve the legacy file once, without replacing an existing backup."""
    import shutil
    import tempfile

    source = config_dir() / "browser.json"
    target = source.with_suffix(".json.bak")
    if not source.is_file() or target.exists():
        return None
    with source.open("rb") as original:
        fd, name = tempfile.mkstemp(prefix=".browser.json.bak-", dir=source.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as backup:
                shutil.copyfileobj(original, backup)
                backup.flush()
                os.fsync(backup.fileno())
            try:
                os.link(temporary, target)
            except FileExistsError:
                return None
            return target
        finally:
            temporary.unlink(missing_ok=True)


def apply_cli_options(argv: list[str]) -> list[str]:
    """Read global overrides before a verb, or after serve/doctor/worker."""
    import argparse

    options = {
        "--profile": "OMNIMCP_PROFILE",
        "--socket": "OMNIMCP_SOCKET",
        "--state-dir": "OMNIMCP_STATE_DIR",
        "--browser-command": "OMNIMCP_BROWSER_COMMAND",
        "--browser-debug-endpoint": "OMNIMCP_BROWSER_DEBUG_ENDPOINT",
    }
    parser = argparse.ArgumentParser(prog="omnimcp", add_help=False, allow_abbrev=False)
    for name in options:
        parser.add_argument(name, choices=PROFILES if name == "--profile" else None)
    overrides = []
    remaining = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        name, separator, _ = arg.partition("=")
        if name in options:
            overrides.append(arg)
            if not separator and index + 1 < len(argv):
                index += 1
                overrides.append(argv[index])
        elif (
            (not remaining and arg in {"serve", "doctor", "worker"})
            or (remaining == ["worker"] and arg in WORKER_COMMANDS)
            or (remaining == ["doctor"] and arg == "--quick")
        ):
            remaining.append(arg)
        else:
            remaining.extend(argv[index:])
            break
        index += 1
    parsed = parser.parse_args(overrides)
    for name, env in options.items():
        value = getattr(parsed, name[2:].replace("-", "_"))
        if value is not None:
            if not value:
                parser.error(f"{name} cannot be empty")
            os.environ[env] = value
    return remaining
