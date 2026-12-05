"""Read-only host probes and a short-lived shared health snapshot."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from pathlib import Path

from omnimcp import config

CACHE_TTL = 30
PROBE_TIMEOUT = 0.35


def worker_check() -> tuple[bool, str]:
    from omnimcp.core.client import rpc

    result = rpc({"op": "worker_ping"}, timeout=PROBE_TIMEOUT)
    if result.get("status") in {"ok", "unsupported"}:
        return True, "worker replied"
    if (
        result.get("status") == "client_timeout"
        or result.get("message") == "Worker socket did not respond."
    ):
        return False, "worker socket is unresponsive; inspect the service before interrupting jobs"
    return False, result.get("message", "worker socket probe failed")


def sqlite_check() -> tuple[bool, str]:
    import sqlite3

    database = config.state_dir() / "state.sqlite3"
    if not database.is_file():
        return False, "state.sqlite3 is absent"
    deadline = time.monotonic() + PROBE_TIMEOUT
    try:
        uri = database.resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=PROBE_TIMEOUT)) as db:
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 1_000)
            db.execute("SELECT id FROM jobs LIMIT 1").fetchone()
            result = db.execute("PRAGMA quick_check(1)").fetchone()
    except sqlite3.Error as exc:
        return False, f"state.sqlite3: {exc}"
    if result == ("ok",):
        return True, "state.sqlite3 quick_check passed"
    return False, f"state.sqlite3 quick_check: {result}"


def browser_check() -> tuple[bool, str]:
    from omnimcp.adapters.browser import Browser

    state = Browser().availability()
    if state["status"] != "available":
        return False, state.get("reason", state["status"])
    endpoint = config.debug_endpoint()
    if not endpoint:
        return True, "configured backend executable is available"
    import urllib.parse
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    url = urllib.parse.urlsplit(endpoint)
    if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
        return False, "browser.debug_endpoint must be an HTTP(S) URL without embedded credentials"
    if url.path in {"", "/"}:
        url = url._replace(path="/json/version")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(url.geturl(), timeout=PROBE_TIMEOUT) as response:
            version = json.loads(response.read(8192))
        if isinstance(version, dict) and isinstance(version.get("Browser"), str):
            return True, "configured debugging endpoint replied"
    except (OSError, ValueError):
        pass
    return False, "configured debugging endpoint did not return browser version information"


DEPENDENCIES = (("worker", worker_check), ("SQLite", sqlite_check), ("browser", browser_check))


def collect(checks):
    results = []
    for name, check in checks:
        try:
            ok, detail = check()
        except Exception as exc:
            ok, detail = False, f"probe failed: {exc}"
        results.append([name, ok, detail])
    return results


def report(results) -> int:
    failures = 0
    for name, ok, detail in results:
        mark = "[ok]  " if ok else "[FAIL]"
        print(f"{mark} {name:12s} {detail}")
        failures += 0 if ok else 1
    if failures:
        print(f"\n{failures} check(s) failed. See docs/help.md and README troubleshooting.")
        return 1
    print("\nAll checks passed. OmniMCP is ready.")
    return 0


def _probe() -> list[list]:
    from omnimcp.cli import _check_events, _check_session

    return collect((("Hyprland", _check_session), ("Hypr events", _check_events), *DEPENDENCIES))


def _cache_path() -> Path:
    directory = config.config_dir()
    files = []
    for name in ("config.toml", "browser.json"):
        try:
            info = (directory / name).stat()
        except FileNotFoundError:
            files.append(None)
        else:
            files.append((info.st_mtime_ns, info.st_size))
    env_keys = (
        "OMNIMCP_SOCKET",
        "OMNIMCP_STATE_DIR",
        "OMNIMCP_BROWSER_COMMAND",
        "OMNIMCP_BROWSER_DEBUG_ENDPOINT",
        "HYPRLAND_INSTANCE_SIGNATURE",
        "WAYLAND_DISPLAY",
        "XDG_STATE_HOME",
        "PATH",
    )
    identity = (directory, files, tuple(os.environ.get(key) for key in env_keys))
    suffix = hashlib.sha256(repr(identity).encode()).hexdigest()[:20]
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return runtime / "omnimcp-health" / f"{suffix}.json"


def _cached(path: Path) -> list[list] | None:
    try:
        if not 0 <= time.time() - path.stat().st_mtime < CACHE_TTL:
            return None
        value = json.loads(path.read_text())
        if (
            isinstance(value, list)
            and value
            and all(
                isinstance(row, list) and len(row) == 3 and isinstance(row[1], bool)
                for row in value
            )
        ):
            return value
    except (OSError, ValueError):
        pass
    return None


def _refresh(path: Path, *, background=False) -> list[list] | None:
    import fcntl
    import tempfile

    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = path.with_suffix(".lock")
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600), "w") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | (fcntl.LOCK_NB if background else 0))
        except BlockingIOError:
            return None
        cached = _cached(path)
        if cached is not None:
            return cached
        results = _probe()
        fd, temporary = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(results, stream)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return results


def quick_checks() -> list[list]:
    try:
        path = _cache_path()
        return _cached(path) or _refresh(path) or _probe()
    except (OSError, ValueError):
        return _probe()


def refresh_in_background():
    import threading

    def refresh():
        with contextlib.suppress(OSError):
            config.backup_browser_config()
        try:
            path = _cache_path()
            if _cached(path) is None:
                _refresh(path, background=True)
        except (OSError, ValueError):
            # Diagnostics cannot delay or block the gateway transport.
            pass

    threading.Thread(target=refresh, daemon=True, name="omnimcp-health").start()
