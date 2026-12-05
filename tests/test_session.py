import os
import socket
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

import pytest

from omnimcp import hyprctl, server, session


@pytest.fixture
def runtime():
    # Unix socket paths have a 107-byte limit on Linux.
    with tempfile.TemporaryDirectory(prefix="omni-") as path, ExitStack() as stack:
        root = Path(path)

        def bind(relative, *, live=True):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            server = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            server.bind(str(target))
            if live:
                server.listen(16)
            else:
                server.close()  # Leave behind the name of a crashed listener.
            return target

        yield root, bind


def test_discovers_missing_vars(runtime, monkeypatch):
    root, bind = runtime
    bind("hypr/abc123_1_2/.socket.sock")
    bind("wayland-1")
    (root / "wayland-1.lock").touch()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    session.ensure_session_env()

    assert os.environ["HYPRLAND_INSTANCE_SIGNATURE"] == "abc123_1_2"
    assert os.environ["WAYLAND_DISPLAY"] == "wayland-1"


def test_ambiguous_sessions_require_explicit_selection(runtime, monkeypatch):
    root, bind = runtime
    first = bind("hypr/old_sig/.socket.sock")
    bind("hypr/new_sig/.socket.sock")
    old = time.time() - 500
    os.utime(first.parent, (old, old))
    dead = root / "hypr" / "dead_sig"
    dead.mkdir(parents=True)  # no .socket.sock → not a live instance
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "dead_sig")

    with pytest.raises(RuntimeError, match="Multiple Hyprland"):
        session.ensure_session_env()

    assert os.environ["HYPRLAND_INSTANCE_SIGNATURE"] == "dead_sig"


def test_preserves_live_explicit_session(runtime, monkeypatch):
    root, bind = runtime
    bind("hypr/discovered/.socket.sock")
    bind("hypr/explicit/.socket.sock")
    bind("wayland-7")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "explicit")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-7")

    session.ensure_session_env()

    assert os.environ["HYPRLAND_INSTANCE_SIGNATURE"] == "explicit"
    assert os.environ["WAYLAND_DISPLAY"] == "wayland-7"


def test_recovers_stale_signature_and_uses_replacement_display(runtime, monkeypatch):
    root, bind = runtime
    bind("hypr/stale/.socket.sock", live=False)
    bind("hypr/live/.socket.sock")
    bind("wayland-0")
    bind("wayland-1")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "stale")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setattr(
        hyprctl, "query", lambda cmd: [{"instance": "live", "wl_socket": "wayland-1"}]
    )

    session.ensure_session_env()

    assert os.environ["HYPRLAND_INSTANCE_SIGNATURE"] == "live"
    assert os.environ["WAYLAND_DISPLAY"] == "wayland-1"


def test_running_desktop_tool_observes_replacement_session(runtime, monkeypatch):
    root, bind = runtime
    bind("hypr/live/.socket.sock")
    bind("wayland-1")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "stale")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")

    def snapshot():
        if os.environ["HYPRLAND_INSTANCE_SIGNATURE"] != "live":
            raise hyprctl.HyprctlError("old socket is gone")
        return {"monitors": [{"name": "replacement"}]}

    monkeypatch.setattr(hyprctl, "snapshot", snapshot)
    monkeypatch.setattr(server.trust, "remember_seat", lambda: None)

    assert server.desktop()["monitors"] == [{"name": "replacement"}]


@pytest.mark.parametrize("previous", [None, "stale"])
def test_graceful_when_nothing_to_discover(tmp_path, monkeypatch, previous):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    if previous:
        monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", previous)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    assert session.ensure_session_env() is None

    assert os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") == previous
    assert "WAYLAND_DISPLAY" not in os.environ


def test_multiple_displays_require_selection(runtime):
    root, bind = runtime
    bind("wayland-0")
    bind("wayland-1")
    with pytest.raises(RuntimeError, match="Multiple Wayland"):
        session.discover_wayland_display(root)


def test_live_signature_recovers_stale_wayland_display(runtime, monkeypatch):
    root, bind = runtime
    bind("hypr/live/.socket.sock")
    bind("wayland-99", live=False)
    bind("wayland-1")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "live")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-99")
    monkeypatch.setattr(
        hyprctl, "query", lambda cmd: [{"instance": "live", "wl_socket": "wayland-1"}]
    )

    assert session.ensure_session_env() == "live"
    assert os.environ["WAYLAND_DISPLAY"] == "wayland-1"


def test_initial_selection_pairs_hyprland_with_its_wayland_display(runtime, monkeypatch):
    root, bind = runtime
    bind("hypr/live/.socket.sock")
    bind("wayland-0")
    bind("wayland-1")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setattr(
        hyprctl, "query", lambda cmd: [{"instance": "live", "wl_socket": "wayland-1"}]
    )

    assert session.ensure_session_env() == "live"
    assert os.environ["WAYLAND_DISPLAY"] == "wayland-1"


def test_discovery_ignores_dead_wayland_socket(runtime):
    root, bind = runtime
    bind("wayland-99", live=False)
    bind("wayland-1")
    assert session.discover_wayland_display(root) == "wayland-1"
