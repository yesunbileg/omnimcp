"""Gateway configuration, probes, and bounded diagnostic retention."""

import concurrent.futures
import contextlib
import json
import os
import socket
import stat
import sys
import threading
import time
import urllib.request

import pytest

from omnimcp import config, health
from omnimcp.adapters.browser import Browser
from omnimcp.core import state
from omnimcp.core.registry import Fault


def test_cli_env_toml_and_browser_backup(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    for key in ("PROFILE", "SOCKET", "STATE_DIR", "BROWSER_COMMAND", "BROWSER_DEBUG_ENDPOINT"):
        monkeypatch.delenv("OMNIMCP_" + key, raising=False)
    folder = config.config_dir()
    folder.mkdir()
    legacy = folder / "browser.json"
    original = json.dumps({"command": ["legacy-browser"]}).encode()
    legacy.write_bytes(original)
    assert config.profile() == "legacy"
    assert config.socket_path() == tmp_path / "runtime/omnimcp-core/worker.sock"
    assert config.browser_command() == ["legacy-browser"]
    backup = config.backup_browser_config()
    assert backup.read_bytes() == original and stat.S_IMODE(backup.stat().st_mode) == 0o600
    legacy.write_text('{"command":["another-browser"]}')
    assert config.backup_browser_config() is None and backup.read_bytes() == original
    (folder / "config.toml").write_text(
        f'profile = "gateway"\n[worker]\nsocket = "{tmp_path}/toml.sock"\n'
        f'state_dir = "{tmp_path}/toml-state"\n[browser]\ncommand = ["toml-browser"]\n'
        'debug_endpoint = "http://127.0.0.1:9222"\n'
    )
    assert config.profile() == "gateway"
    assert config.socket_path() == tmp_path / "toml.sock"
    assert config.state_dir() == tmp_path / "toml-state"
    assert config.browser_command() == ["toml-browser"]
    monkeypatch.setenv("OMNIMCP_PROFILE", "compact")
    monkeypatch.setenv("OMNIMCP_SOCKET", str(tmp_path / "env.sock"))
    assert config.profile() == "compact" and config.socket_path().name == "env.sock"
    assert config.apply_cli_options(
        [
            "--profile=legacy",
            "doctor",
            "--quick",
            "--socket",
            str(tmp_path / "cli.sock"),
            "--browser-command",
            '["cli-browser"]',
        ]
    ) == ["doctor", "--quick"]
    assert config.profile() == "legacy" and config.socket_path().name == "cli.sock"
    assert config.browser_command() == ["cli-browser"]
    assert config.debug_endpoint() == "http://127.0.0.1:9222"
    assert config.apply_cli_options(["launch", "--", "demo", "--profile", "other"]) == [
        "launch",
        "--",
        "demo",
        "--profile",
        "other",
    ]


def test_quick_cache_and_background_refresh(tmp_path, monkeypatch):
    path = tmp_path / "health/check.json"
    monkeypatch.setattr(health, "_cache_path", lambda: path)
    monkeypatch.setattr(config, "backup_browser_config", lambda: None)
    verified = threading.Event()
    release = threading.Event()

    def probe():
        verified.set()
        assert release.wait(timeout=4)
        return [["fake", True, "updated"]]

    old = [["fake", True, "fresh"]]
    path.parent.mkdir()
    path.write_text(json.dumps(old))
    monkeypatch.setattr(health, "_probe", probe)
    assert health.quick_checks() == old and not verified.is_set()
    expired = time.time() - health.CACHE_TTL - 2
    os.utime(path, (expired, expired))
    health.refresh_in_background()
    assert verified.wait(timeout=2)
    release.set()
    assert health.quick_checks() == [["fake", True, "updated"]]


def test_hung_worker_is_reported_without_interrupting(tmp_path, monkeypatch):
    path = tmp_path / "worker.sock"
    monkeypatch.setenv("OMNIMCP_SOCKET", str(path))
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path))
        path.chmod(0o600)
        sock.listen()
        ok, detail = health.worker_check()
        assert not ok and "unresponsive" in detail
        assert path.is_socket()


def test_explicit_browser_debug_probe_only(monkeypatch):
    monkeypatch.setattr(Browser, "availability", lambda self: {"status": "available"})
    calls = []

    class Opener:
        def open(self, url, timeout):
            from io import BytesIO

            calls.append(url)
            return BytesIO(b'{"Browser":"Chrome/1","webSocketDebuggerUrl":"ws://localhost/test"}')

    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(config, "debug_endpoint", lambda: "")
    assert health.browser_check()[0] and not calls
    monkeypatch.setattr(config, "debug_endpoint", lambda: "http://127.0.0.1:9222")
    assert health.browser_check()[0] and calls == ["http://127.0.0.1:9222/json/version"]


def test_diagnostic_quota_preserves_existing_outputs_until_offline_cleanup(tmp_path, monkeypatch):
    from omnimcp.core.retention import prune_artifacts, record_policy

    monkeypatch.setattr(state, "DIAGNOSTIC_BUDGET", 12)
    store = state.Store(tmp_path / "state")
    preserved = store.put(b"legacy log", "command-output")
    backup = store.put(b"backup contents", "backup-bytes")
    oldest = store.put_output(b"old", "command-output")
    job = store.create_job("command.exec")
    active, active_path = store.reserve_output("command-output", 5, job)
    active_path.write_bytes(b"hello")
    with pytest.raises(Fault, match="budget"):
        store.put_output(b"1234567", "application/json")
    assert store.read(oldest)["data"] == "old"
    assert store.read(active)["data"] == "hello"
    assert store.read(preserved)["data"] == "legacy log"
    assert store.read(backup)["data"] == "backup contents"
    store.finish_output(active)
    store.update_job(job, "succeeded")
    with pytest.raises(Fault, match="budget"):
        store.reserve_output("command-output", 8)
    root = store.root
    store.close()
    # Explicit, offline operator cleanup; never delete a previous artifact on admission.
    record_policy(root, readonly=False, dry_run=False)
    prune_artifacts(root, max_bytes=0, apply=True)
    with contextlib.closing(state.Store(root)) as reopened:
        new = reopened.put_output(b"1234567", "application/json")
        assert reopened.read(new)["data"] == "1234567"
        with pytest.raises(Fault, match="expired"):
            reopened.read(oldest)


def test_job_preview_uses_the_same_bytes_as_the_diagnostic_artifact(tmp_path, monkeypatch):
    from omnimcp.core.retention import prune_artifacts, record_policy

    monkeypatch.setattr(state, "DIAGNOSTIC_BUDGET", 12)
    store = state.Store(tmp_path / "state")
    ref = store.create_job("command.exec")
    payload = b"hello world"
    output = store.put_output(payload, "command-output", ref)
    result = {"status": "ok", "text": payload.decode(), "output": output}
    store.update_job(ref, "succeeded", result)
    assert payload.decode() not in store.db.execute("SELECT result FROM jobs").fetchone()[0]
    assert store.job(ref)["result"] == result
    with pytest.raises(Fault, match="budget"):
        store.put_output(b"replacement", "command-output")
    assert store.job(ref)["result"] == result
    root = store.root
    store.close()
    record_policy(root, readonly=False, dry_run=False)
    prune_artifacts(root, max_bytes=0, apply=True)
    with contextlib.closing(state.Store(root)) as reopened:
        expired = reopened.job(ref)["result"]
        assert expired["status"] == "ok" and expired["expired_previews"] == ["text"]
        new = reopened.put_output(b"replacement", "command-output")
        assert reopened.read(new)["data"] == "replacement"


def test_concurrent_capture_reservations_obey_disk_budget(tmp_path, monkeypatch):
    from omnimcp.core.retention import prune_artifacts, record_policy

    monkeypatch.setattr(state, "DIAGNOSTIC_BUDGET", 60)
    store = state.Store(tmp_path / "state")

    def produce(_):
        try:
            ref, path = store.reserve_output("pty-output", 20)
        except Fault as exc:
            assert exc.code == "output_limit"
            return None
        path.write_bytes(b"x" * 20)
        return ref

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        refs = [ref for ref in pool.map(produce, range(12)) if ref]
    assert len(refs) == 3
    assert sum(path.stat().st_size for path in store.artifacts.iterdir()) == 60
    for ref in refs:
        store.finish_output(ref)
    with pytest.raises(Fault, match="budget"):
        store.put_output(b"y" * 60, "command-output")
    assert all(store.read(ref)["data"] == "x" * 20 for ref in refs)
    root = store.root
    store.close()
    record_policy(root, readonly=False, dry_run=False)
    prune_artifacts(root, max_bytes=0, apply=True)
    with contextlib.closing(state.Store(root)) as reopened:
        reopened.put_output(b"y" * 60, "command-output")
        assert sum(path.stat().st_size for path in reopened.artifacts.iterdir()) == 60


def test_managed_stdio_browser_reconnects_on_the_next_call(tmp_path, monkeypatch):
    fixture = tmp_path / "browser.py"
    marker = tmp_path / "started"
    fixture.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "from mcp.server.fastmcp import FastMCP\n"
        "marker = Path(sys.argv[1])\n"
        "first = not marker.exists()\n"
        "marker.touch()\n"
        "app = FastMCP('browser test')\n"
        "@app.tool()\n"
        "def browser_snapshot():\n"
        "    if first:\n"
        "        os._exit(42)\n"
        "    return 'ready'\n"
        "app.run()\n"
    )
    monkeypatch.setenv(
        "OMNIMCP_BROWSER_COMMAND", json.dumps([sys.executable, str(fixture), str(marker)])
    )
    backend = Browser()
    try:
        with pytest.raises(Fault, match="backend stopped"):
            backend.call("browser_snapshot", {}, timeout=8)
        assert backend.call("browser_snapshot", {}, timeout=8)["content"][0]["text"] == "ready"
    finally:
        backend.close()
