"""Session discovery for stripped environments and compositor restarts.

Desktop apps launched via dbus/systemd activation often run their MCP
servers without the session variables a terminal has, notably
HYPRLAND_INSTANCE_SIGNATURE and WAYLAND_DISPLAY. Both are
recoverable from the filesystem, because the sockets they point at live
in deterministic places:

    $XDG_RUNTIME_DIR/hypr/<instance-signature>/.socket.sock
    $XDG_RUNTIME_DIR/wayland-<n>

Keep a live selection. If it disappears, rediscover only when there is
an unambiguous replacement.
"""

from __future__ import annotations

import os
import socket
import threading
from pathlib import Path

from omnimcp import hyprctl

_selection_lock = threading.Lock()


def _runtime_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")


def _listening(path: Path) -> bool:
    if not path.is_socket():
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        try:
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            return False
        except OSError as exc:
            raise RuntimeError(f"Cannot verify the session socket: {exc}") from exc
    return True


def discover_hyprland_instance(runtime: Path) -> str | None:
    hypr = runtime / "hypr"
    if not hypr.is_dir():
        return None
    live = [d for d in hypr.iterdir() if _listening(d / ".socket.sock")]
    if not live:
        return None
    if len(live) > 1:
        raise RuntimeError(
            "Multiple Hyprland sessions: set HYPRLAND_INSTANCE_SIGNATURE explicitly."
        )
    return live[0].name


def discover_wayland_display(runtime: Path) -> str | None:
    socks = [p.name for p in runtime.glob("wayland-*") if _listening(p)]
    if len(socks) > 1:
        raise RuntimeError("Multiple Wayland displays: set WAYLAND_DISPLAY explicitly.")
    return socks[0] if socks else None


def _wayland_for_instance(runtime: Path, signature: str | None) -> str | None:
    if signature:
        try:
            instances = hyprctl.query("instances")
        except hyprctl.HyprctlError:
            instances = []
        for instance in instances:
            if instance.get("instance") == signature and (display := instance.get("wl_socket")):
                return display if _listening(runtime / display) else None
    return discover_wayland_display(runtime)


def ensure_session_env() -> str | None:
    """Fill missing variables and return the live Hyprland signature, if any."""
    with _selection_lock:
        runtime = _runtime_dir()
        previous = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or None
        signature = previous
        if not signature or not _listening(runtime / "hypr" / signature / ".socket.sock"):
            signature = discover_hyprland_instance(runtime)
        replacing = previous is not None and signature != previous
        if replacing and signature is None:
            return None

        previous_display = os.environ.get("WAYLAND_DISPLAY")
        display = previous_display
        # The display and Hyprland IPC socket must belong to the same session.
        # A surviving environment variable is not evidence its listener survived.
        if signature != previous or not display or not _listening(runtime / display):
            display = _wayland_for_instance(runtime, signature)

        os.environ.setdefault("XDG_RUNTIME_DIR", str(runtime))
        if display:
            os.environ["WAYLAND_DISPLAY"] = display
        elif replacing or previous_display:
            os.environ.pop("WAYLAND_DISPLAY", None)
        if signature and signature != previous:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = signature
            hyprctl.forget_provider()
        return signature
