"""Independent regression tests, entirely mocked; no live prompt or credential access."""

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_chatgpt_sessions import Remote, complete

from omnimcp import chatgpt_sessions as sessions
from omnimcp.core.execution import Context
from omnimcp.core.state import Store


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-test", "scope"))
    remote = Remote()
    monkeypatch.setattr(sessions.api, "run", remote.run)
    monkeypatch.setenv("OMNIMCP_AGENT_REPORT_ROOT", str(tmp_path / "reports"))
    store = Store(tmp_path / "store")
    control = sessions.Sessions(store)
    yield control, Context(store), remote
    remote.release.set()
    control.close()
    store.close()


def test_slow_import_does_not_hold_queue_lock(fixture, monkeypatch):
    control, ctx, remote = fixture
    entered, release = threading.Event(), threading.Event()
    cid = str(uuid.uuid4())

    def slow_conversation(transport, reference):
        assert reference == cid
        entered.set()
        assert release.wait(5), "test did not release mock network"
        return {"conversation_id": cid}

    monkeypatch.setattr(sessions, "_remote", lambda *a, **k: object())
    monkeypatch.setattr(sessions.api, "_conversation", slow_conversation)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(control.send, ctx, "import old", chat=cid)
        try:
            assert entered.wait(2)
            independent = pool.submit(control.send, ctx, "unrelated", name="independent")
            result = independent.result(timeout=1)
            assert complete(control, ctx, result)["answer"] == "unrelated"
        finally:
            release.set()
        assert complete(control, ctx, slow.result(timeout=2))["answer"] == "import old"


def test_unknown_read_never_calls_remote(fixture, monkeypatch):
    control, ctx, remote = fixture

    def forbidden(*args, **kwargs):
        raise AssertionError("Remote read forbidden")

    monkeypatch.setattr(sessions, "_remote", forbidden)
    monkeypatch.setattr(sessions.api, "_conversation", forbidden)
    with pytest.raises(Exception) as exc:
        control.read(ctx, chat=str(uuid.uuid4()))
    assert getattr(exc.value, "code", None) == "not_found"
    assert not remote.posts


def test_session_replace_keeps_lock_inode_and_old_file_on_failure(tmp_path, monkeypatch):
    import json
    import os
    import stat

    import pytest

    from omnimcp.chatgpt_private import atomic_session, session_lock

    path = tmp_path / "session.json"
    path.write_text('{"version": 1}')
    path.chmod(0o600)
    with session_lock(path):
        lock = path.with_name(path.name + ".lock")
        inode = lock.stat().st_ino
        original = os.replace

        def fail_replace(*args):
            raise OSError("simulated failure before rename")

        monkeypatch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError):
            atomic_session(path, {"version": 2})
        assert json.loads(path.read_text()) == {"version": 1}
        assert not list(tmp_path.glob(".session-*"))
        monkeypatch.setattr(os, "replace", original)
        atomic_session(path, {"version": 2})
        assert json.loads(path.read_text()) == {"version": 2}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert lock.stat().st_ino == inode
    with session_lock(path):
        assert lock.stat().st_ino == inode


def test_four_independent_chats_and_fifo(fixture):
    control, ctx, remote = fixture
    remote.release.clear()
    try:
        jobs = [control.send(ctx, str(i), name=f"independent-{i}") for i in range(4)]
        deadline = time.monotonic() + 3
        while len(remote.posts) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(remote.posts) == 4
        follow = control.send(ctx, "follow", chat="independent-0")
        assert control.read(ctx, job_id=follow["job_id"])["status"] == "queued"
        assert len(remote.posts) == 4
    finally:
        remote.release.set()
    for job in jobs:
        complete(control, ctx, job)
    assert complete(control, ctx, follow)["answer"] == "follow"
    assert remote.posts[-1][2] == "follow"


def test_unknown_is_not_recovered_or_reposted(fixture):
    control, ctx, remote = fixture
    remote.mode = "uncertain"
    first = control.send(ctx, "first", name="recover-auto", request_id="one")
    result = control.read(ctx, job_id=first["job_id"], wait_s=2)
    assert result["status"] == "unknown" and result["answer"] == "first"
    assert len(remote.posts) == 1 and remote.recoveries == 0


def test_prepost_transient_retry_uses_same_durable_message_id(fixture, monkeypatch):
    control, ctx, remote = fixture
    attempts = []

    def transient(proxy, prompt, conversation_id="", timeout_s=600):
        attempts.append(proxy.chatgpt_message_id)
        if len(attempts) == 1:
            return {"status": "network_error", "submitted": False}
        return remote.run(proxy, prompt, conversation_id, timeout_s)

    monkeypatch.setattr(sessions.api, "run", transient)
    first = control.send(ctx, "retry me", name="retry", request_id="durable")
    follow = control.send(ctx, "next", chat="retry", request_id="next")
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        with control.condition:
            if control._turn(follow["job_id"])["state"] == "completed":
                break
        time.sleep(0.02)
    assert complete(control, ctx, first)["answer"] == "retry me"
    assert complete(control, ctx, follow)["answer"] == "next"
    assert len(attempts) == 3 and attempts[0] == attempts[1] != attempts[2]
    assert [post[2] for post in remote.posts] == ["retry me", "next"]
    replay = control.send(ctx, "retry me", name="retry", request_id="durable")
    assert replay["job_id"] == first["job_id"] and len(remote.posts) == 2


def test_busy_chat_requires_explicit_unsent_retry(fixture, monkeypatch):
    control, ctx, remote = fixture
    initial = complete(control, ctx, control.send(ctx, "initial", name="busy"))
    cid = initial["conversation_id"]

    def busy(proxy, prompt, conversation_id="", timeout_s=600):
        return {"status": "conversation_busy", "submitted": False, "conversation_id": cid}

    monkeypatch.setattr(sessions.api, "run", busy)
    blocked = control.send(ctx, "wait", chat="busy", request_id="blocked")
    assert control.read(ctx, job_id=blocked["job_id"], wait_s=2)["status"] == "blocked"
    later = control.send(ctx, "later", chat="busy")
    assert control.read(ctx, job_id=later["job_id"])["blocked_by"] == blocked["job_id"]
    monkeypatch.setattr(sessions.api, "run", remote.run)
    same = control.send(ctx, "wait", chat="busy", request_id="blocked")
    assert same["job_id"] == blocked["job_id"]
    assert complete(control, ctx, same)["answer"] == "wait"
    assert complete(control, ctx, later)["answer"] == "later"


def test_sync_facade_completed_or_pending_and_continuation(fixture):
    control, ctx, remote = fixture
    done = control.agent(
        ctx, "short answer", action="spawn_agent", request_id="sync-short", wait_s=3
    )
    assert done["status"] == "completed" and done["answer"] == "short answer"
    remote.release.clear()
    try:
        pending = control.agent(
            ctx, "long task", action="spawn_agent", request_id="sync-long", wait_s=0.1
        )
        assert pending["status"] != "completed"
        assert pending["job_id"] and pending["request_id"] == "sync-long"
        assert "continuation" in pending
        same = control.agent(
            ctx, "long task", action="spawn_agent", request_id="sync-long", wait_s=0.1
        )
        assert same["job_id"] == pending["job_id"]
        conflict = control.agent(
            ctx, "different task", action="spawn_agent", request_id="sync-long", wait_s=0.1
        )
        assert conflict["status"] == "request_conflict"
    finally:
        remote.release.set()
    resumed = control.agent(ctx, job_id=pending["job_id"], wait_s=3)
    assert resumed["status"] == "completed" and resumed["answer"] == "long task"
    assert [post[2] for post in remote.posts] == ["short answer", "long task"]


def test_sync_facade_long_answer_has_full_artifact(fixture):
    from pathlib import Path

    control, ctx, remote = fixture
    remote.answer_override = "Монгол answer\n" * 2000
    result = control.agent(
        ctx, "produce artifact", action="spawn_agent", request_id="sync-artifact", wait_s=3
    )
    assert result["status"] == "completed"
    assert result["answer_delivery"] == "artifact"
    assert result["answer_artifact"] and result["answer_preview"]
    assert Path(result["answer_path"]).read_text() == remote.answer_override
    assert result["answer_bytes"] == len(remote.answer_override.encode())


def test_core_restart_preserves_only_durable_chatgpt_jobs(fixture):
    control, ctx, remote = fixture
    remote.release.clear()
    try:
        first = control.send(ctx, "first", name="restart-guard")
        queued = control.send(ctx, "queued", chat="restart-guard")
        orphan = ctx.store.create_job("chatgpt.send")
        generic = ctx.store.create_job("file.write")
        with control.condition:
            ctx.store.recover()
            assert ctx.store.job(queued["job_id"])["status"] == "queued"
            assert ctx.store.job(first["job_id"])["status"] in {"queued", "running"}
            assert ctx.store.job(orphan)["status"] == "interrupted"
            assert ctx.store.job(generic)["status"] == "interrupted"
    finally:
        remote.release.set()
    assert complete(control, ctx, first)["answer"] == "first"
    assert complete(control, ctx, queued)["answer"] == "queued"
