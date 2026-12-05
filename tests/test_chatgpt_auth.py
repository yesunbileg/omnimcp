"""Renewal, per-turn credentials, cancellation and sandbox boundaries."""

import base64
import io
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from omnimcp import chatgpt_auth as auth
from omnimcp.adapters import chatgpt as backend
from omnimcp.core.execution import Context
from omnimcp.core.registry import Fault
from omnimcp.core.state import Store

SECRET = "private-auth-fixture-never-print"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    path = tmp_path / "session.json"
    saved = {
        "version": 1,
        "project_id": "g-p-test",
        "expires_at": 1,
        "authentication": auth.MODE,
        "tickets": [],
        "headers": {"authorization": SECRET, "cookie": "session=" + SECRET},
        "template": {"model": "fixture"},
    }
    path.write_text(json.dumps(saved))
    path.chmod(0o600)
    monkeypatch.setenv("OMNIMCP_CHATGPT_SESSION", str(path))
    monkeypatch.setattr(auth, "runtime_config", lambda *a: {"profile": list(range(25))})
    store = Store(tmp_path / "store")
    yield path, Context(store)
    store.close()


class AuthNetwork:
    def __init__(self):
        self.calls = []
        self.number = 0
        self.failure = None

    def open(self, request, timeout):
        self.calls.append(request)
        if self.failure:
            raise self.failure
        path = request.full_url.split("chatgpt.com", 1)[1]
        if path == "/api/auth/session":
            value = {"accessToken": SECRET + "-renewed"}
        elif path.endswith("/prepare"):
            value = {
                "prepare_token": SECRET,
                "proofofwork": {"required": False},
                "turnstile": {"required": False},
            }
        elif path.endswith("/finalize"):
            self.number += 1
            value = {"token": f"fresh-{self.number}", "expire_at": time.time() + 600}
        else:
            raise AssertionError(path)
        return io.BytesIO(json.dumps(value).encode())


def test_expired_tickets_renew_over_http_and_never_persist_turn_tokens(setup, monkeypatch):
    path, ctx = setup
    network = AuthNetwork()
    monkeypatch.setattr(auth.urllib.request, "build_opener", lambda *a: network)
    result = auth.renew(ctx, path, time.monotonic() + 30)
    assert result["headers"]["openai-sentinel-chat-requirements-token"] == "fresh-1"
    saved = json.loads(path.read_text())
    assert saved["tickets"] == []
    assert saved["headers"]["authorization"] == "Bearer " + SECRET + "-renewed"
    assert not any(k.startswith("openai-sentinel-") for k in saved["headers"])
    assert len(network.calls) == 3
    assert "Authorization" not in network.calls[0].headers
    assert "Cookie" not in network.calls[1].headers
    assert all(
        SECRET.encode() not in p.read_bytes() for p in ctx.store.root.rglob("*") if p.is_file()
    )


def test_parallel_renewal_gives_each_turn_its_own_credential(setup, monkeypatch):
    path, ctx = setup
    network = AuthNetwork()
    monkeypatch.setattr(auth.urllib.request, "build_opener", lambda *a: network)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: auth.renew(ctx, path, time.monotonic() + 30), range(3)))
    tokens = {r["headers"]["openai-sentinel-chat-requirements-token"] for r in results}
    assert tokens == {"fresh-1", "fresh-2", "fresh-3"}
    assert len(network.calls) == 7
    assert sum(r.full_url.endswith("/api/auth/session") for r in network.calls) == 1
    assert json.loads(path.read_text())["tickets"] == []


def test_recovery_refreshes_login_without_message_verification(setup, monkeypatch):
    path, ctx = setup
    network = AuthNetwork()
    monkeypatch.setattr(auth.urllib.request, "build_opener", lambda *a: network)
    result = auth.renew(ctx, path, time.monotonic() + 30, integrity=False)
    assert len(network.calls) == 1
    assert not any(k.startswith("openai-sentinel-") for k in result["headers"])


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_http_rejection_has_no_retry_or_private_output(setup, monkeypatch, status):
    import urllib.error

    path, ctx = setup
    network = AuthNetwork()
    network.failure = urllib.error.HTTPError(
        "https://chatgpt.com", status, SECRET, {}, io.BytesIO()
    )
    monkeypatch.setattr(auth.urllib.request, "build_opener", lambda *a: network)
    with pytest.raises(Fault) as error:
        auth.renew(ctx, path, time.monotonic() + 30)
    assert error.value.result()["http_status"] == status
    assert SECRET not in str(error.value.result())
    assert len(network.calls) == 1


def test_missing_runtime_does_not_fall_back_to_legacy_tickets(setup, monkeypatch):
    path, ctx = setup

    def unsupported(*args, **kwargs):
        raise Fault("unsupported_vm_challenge", "unsupported")

    monkeypatch.setattr(auth, "renew", unsupported)
    result = backend.run(ctx, "test")
    assert result["status"] == "unsupported_vm_challenge"
    assert result["submitted"] is False


def test_authentication_deadline_prevents_network_access(setup, monkeypatch):
    path, ctx = setup
    network = AuthNetwork()
    monkeypatch.setattr(auth.urllib.request, "build_opener", lambda *a: network)
    with pytest.raises(Fault) as error:
        auth.renew(ctx, path, time.monotonic() - 1)
    assert error.value.code == "timeout"
    assert not network.calls


def test_lock_wait_obeys_cancellation(setup):
    import fcntl

    path, ctx = setup
    lock = path.with_name(path.name + ".lock")
    lock.touch(mode=0o600)
    with lock.open("rb") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(Fault) as error:
            auth.renew(ctx, path, time.monotonic() + 0.1)
    assert error.value.code == "timeout"


def test_private_file_rejects_symlinks_permissions_and_fifos(tmp_path):
    target = tmp_path / "secret"
    target.write_text(SECRET)
    target.chmod(0o644)
    with pytest.raises(Fault):
        auth.private_file(target)
    target.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(Fault):
        auth.private_file(link)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(Fault):
        auth.private_file(fifo)


def test_vm_rejects_server_error_encoded_as_proof(monkeypatch):
    class Child:
        returncode = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def communicate(self, *a, **kw):
            return json.dumps(
                {"token": base64.b64encode(b"12: TypeError: " + SECRET.encode()).decode()}
            ), ""

    monkeypatch.setattr(auth.subprocess, "Popen", lambda *a, **kw: Child())
    with pytest.raises(Fault) as error:
        auth.compute_vm(
            {"source": "fixture", "profile": [], "snapshot": {}, "libraries": []},
            "key",
            {"required": True, "dx": "fixture"},
            lambda: None,
        )
    assert error.value.code == "unsupported_vm_challenge"
    assert SECRET not in str(error.value.result())


def test_runtime_module_is_hash_pinned(tmp_path):
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps({"version": 1, "project_id": "g-p-test", "source": SECRET}))
    path.chmod(0o600)
    with pytest.raises(Fault) as error:
        auth.runtime_config(tmp_path / "session.json", "g-p-test")
    assert SECRET not in str(error.value.result())


def test_vm_sandbox_cannot_read_host_files_or_environment(tmp_path, monkeypatch):
    if not all(Path(p).exists() for p in ["/usr/bin/bwrap", "/usr/bin/node", "/usr/bin/prlimit"]):
        pytest.skip("Linux isolated runtime tools unavailable")
    import re
    import subprocess

    output = subprocess.run(
        ["ldd", "/usr/bin/node"], capture_output=True, text=True, check=True
    ).stdout
    libraries = sorted(set(re.findall(r"/[^\s()]+", output)))
    canary = tmp_path / "host-secret"
    canary.write_text(SECRET)
    monkeypatch.setenv("OMNIMCP_TEST_SECRET", SECRET)
    source = """(function(a,b,c){
      function o(){return 'unused'}function p(){}
      b.f=async()=>{
        const process=setTimeout.constructor('return process')();
        const fs=process.getBuiltinModule('fs');
        let read=false;
        try{fs.readFileSync(PATH);read=true}catch{}
        return {turnstileToken:btoa(JSON.stringify({
          host_file_read:read,secret_environment:!!process.env.OMNIMCP_TEST_SECRET
        }))};
      };
    });""".replace("PATH", json.dumps(str(canary)))
    token = auth.compute_vm(
        {
            "source": source,
            "profile": [0] * 25,
            "snapshot": {
                "screen": {},
                "navigator": {},
                "storage": {},
                "location": {},
                "history": {},
                "document": {"scripts": [], "build": None},
                "recorded": {"measurements": [], "webgl": {}},
            },
            "libraries": libraries,
        },
        "key",
        {"required": True, "dx": "fixture"},
        lambda: None,
    )
    assert json.loads(base64.b64decode(token)) == {
        "host_file_read": False,
        "secret_environment": False,
    }
