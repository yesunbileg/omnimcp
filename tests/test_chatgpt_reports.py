"""Filesystem handoff, stream ordering, restart and zero remote answer requests."""

import hashlib
import json
import os
import threading
import uuid

import pytest

from omnimcp import chatgpt_sessions as sessions
from omnimcp.chatgpt_reports import MAX_BYTES, Reports, publish
from omnimcp.core.execution import Context
from omnimcp.core.registry import Fault
from omnimcp.core.state import Store

JOB = "j0123456789abcdef"
NONCE = "nonce-for-test"


@pytest.fixture
def reports(tmp_path):
    events = []
    notified = threading.Event()

    def callback(job):
        events.append(job)
        notified.set()

    r = Reports(tmp_path / "reports", callback)
    r.register(JOB, NONCE, create=True)
    yield r, notified, events
    r.close()


def put(path, data):
    path.write_bytes(data)
    path.chmod(0o600)


def marker(path, **overrides):
    raw = b"valid report"
    value = {
        "job_id": JOB,
        "nonce": NONCE,
        "status": "ok",
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        **overrides,
    }
    put(path / "done.json", json.dumps(value).encode())


def test_inotify_and_atomic_marker(reports):
    r, notified, events = reports
    raw = "Монгол report\n".encode()
    publish(r.path, JOB, "ok", raw)
    assert notified.wait(2)
    assert JOB in events
    assert r.read(JOB, NONCE)[1] == raw
    assert (r.path / JOB).stat().st_mode & 0o077 == 0
    assert (r.path / JOB / "report.md").stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError):
        publish(r.path, JOB, "error", b"second report")


@pytest.mark.parametrize(
    "invalid",
    [
        "wrong_job",
        "wrong_nonce",
        "bad_hash",
        "bad_size",
        "partial",
        "marker_symlink",
        "report_symlink",
        "oversize",
        "invalid_utf8",
        "hardlink",
        "permissive",
    ],
)
def test_reject_invalid_reports(reports, tmp_path, invalid):
    r, _, _ = reports
    path = r.path / JOB
    put(path / "report.md", b"valid report")
    if invalid == "wrong_job":
        marker(path, job_id="jffffffffffffffff")
    elif invalid == "wrong_nonce":
        marker(path, nonce="wrong")
    elif invalid == "bad_hash":
        marker(path, sha256="0" * 64)
    elif invalid == "bad_size":
        marker(path, bytes=999)
    elif invalid == "partial":
        put(path / "done.json", b'{"job_id":')
    elif invalid == "marker_symlink":
        marker(path)
        (path / "done.json").rename(tmp_path / "marker")
        (path / "done.json").symlink_to(tmp_path / "marker")
    elif invalid == "report_symlink":
        marker(path)
        (path / "report.md").rename(tmp_path / "report")
        (path / "report.md").symlink_to(tmp_path / "report")
    elif invalid == "oversize":
        raw = b"x" * (MAX_BYTES + 1)
        put(path / "report.md", raw)
        marker(path, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    elif invalid == "invalid_utf8":
        raw = b"\xff"
        put(path / "report.md", raw)
        marker(path, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    elif invalid == "hardlink":
        marker(path)
        os.link(path / "report.md", tmp_path / "linked")
    elif invalid == "permissive":
        marker(path)
        (path / "report.md").chmod(0o644)
    assert r.read(JOB, NONCE) is None


def test_refuse_replaced_job_directory_and_traversal(reports, tmp_path):
    r, _, _ = reports
    publish(r.path, JOB, "ok", b"sealed")
    path = r.path / JOB
    path.rename(tmp_path / "outside")
    path.symlink_to(tmp_path / "outside", target_is_directory=True)
    assert r.read(JOB, NONCE) is None
    with pytest.raises((OSError, ValueError)):
        r.register("../outside", NONCE, create=True)


def test_report_written_before_watch_registration(tmp_path):
    path = tmp_path / "reports"
    first = Reports(path, lambda _: None)
    first.register(JOB, NONCE, create=True)
    first.close()
    publish(path, JOB, "ok", b"before restart")
    second = Reports(path, lambda _: None)
    try:
        second.register(JOB, NONCE)
        assert second.read(JOB, NONCE)[1] == b"before restart"
    finally:
        second.close()


@pytest.fixture
def control(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIMCP_AGENT_REPORT_ROOT", str(tmp_path / "reports"))
    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-test", "scope"))

    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected remote HTTP read")

    monkeypatch.setattr(sessions, "_remote", forbidden)
    monkeypatch.setattr(sessions.api, "_conversation", forbidden)
    monkeypatch.setattr(sessions.api.Transport, "open", forbidden)
    store = Store(tmp_path / "state")
    ctl = sessions.Sessions(store)
    yield ctl, Context(store), monkeypatch
    ctl.close()
    store.close()


def submit(proxy, cid=""):
    cid = cid or str(uuid.uuid4())
    proxy.progress({"submitted": True, "conversation_id": cid})
    return {"status": "ok", "submitted": True, "stream_done": True, "conversation_id": cid}


def test_report_before_stream_does_not_release_fifo(control):
    ctl, ctx, mp = control
    report_done = threading.Event()
    release = threading.Event()
    posts = []

    def run(proxy, prompt, cid="", timeout_s=600):
        result = submit(proxy, cid)
        posts.append(proxy.job_id)
        publish(ctl.reports.path, proxy.job_id, "ok", b"report")
        report_done.set()
        if len(posts) == 1:
            assert release.wait(3)
        return result

    mp.setattr(sessions.api, "run", run)
    first = ctl.send(ctx, "original", name="fifo")
    try:
        assert report_done.wait(2)
        second = ctl.send(ctx, "next", chat="fifo")
        assert ctl.read(ctx, job_id=first["job_id"])["status"] == "running"
        assert ctl.read(ctx, job_id=second["job_id"])["status"] == "queued"
        assert len(posts) == 1
    finally:
        release.set()
    assert ctl.read(ctx, job_id=first["job_id"], wait_s=2)["status"] == "completed"
    assert ctl.read(ctx, job_id=second["job_id"], wait_s=2)["status"] == "completed"


def test_stream_before_report_and_late_cancel(control):
    ctl, ctx, mp = control
    posts = []

    def run(proxy, prompt, cid="", timeout_s=600):
        posts.append(proxy.job_id)
        return submit(proxy, cid)

    mp.setattr(sessions.api, "run", run)
    first = ctl.send(ctx, "original", name="fifo")
    second = ctl.send(ctx, "next", chat="fifo")
    assert ctl.read(ctx, job_id=first["job_id"], wait_s=0.1)["status"] == "running"
    assert len(posts) == 1
    publish(ctl.reports.path, first["job_id"], "ok", b"first")
    assert ctl.read(ctx, job_id=first["job_id"], wait_s=2)["answer"] == "first"
    assert ctl.read(ctx, job_id=second["job_id"], wait_s=0.1)["status"] == "running"
    ctl.cancel(ctx, job_id=second["job_id"])
    publish(ctl.reports.path, second["job_id"], "ok", b"late")
    value = ctl.read(ctx, job_id=second["job_id"], wait_s=0.1)
    assert value["status"] == "cancelled" and "answer" not in value


def test_missing_report_no_remote_fallback(control):
    ctl, ctx, mp = control
    posts = []

    def run(proxy, prompt, cid="", timeout_s=600):
        posts.append(proxy.job_id)
        return submit(proxy, cid)

    mp.setattr(sessions.api, "run", run)
    first = ctl.send(ctx, "missing", timeout_s=1, request_id="same")
    result = ctl.read(ctx, job_id=first["job_id"], wait_s=2)
    assert result["status"] == "unknown" and result["error"] == "report_missing"
    assert result["remote_state"] == "finished" and "answer" not in result
    assert ctl.send(ctx, "missing", timeout_s=1, request_id="same")["job_id"] == first["job_id"]
    assert posts == [first["job_id"]]


def test_terminal_failure_no_remote_fallback(control):
    ctl, ctx, mp = control

    def run(proxy, prompt, cid="", timeout_s=600):
        result = submit(proxy, cid)
        return {**result, "status": "interrupted", "stream_done": False}

    mp.setattr(sessions.api, "run", run)
    first = ctl.send(ctx, "terminal unavailable", timeout_s=1)
    result = ctl.read(ctx, job_id=first["job_id"], wait_s=2)
    assert result["status"] == "unknown" and result["error"] == "report_missing"
    assert result["remote_state"] == "unknown"
    with pytest.raises(Fault):
        ctl.read(ctx, chat=str(uuid.uuid4()))


def test_original_prompt_and_error_report(control):
    ctl, ctx, mp = control
    original = "  Preserve exact text\n\n"
    seen = []

    def run(proxy, prompt, cid="", timeout_s=600):
        seen.append(prompt)
        result = submit(proxy, cid)
        publish(ctl.reports.path, proxy.job_id, "error", b"task failed")
        return result

    mp.setattr(sessions.api, "run", run)
    job = ctl.send(ctx, original)
    value = ctl.read(ctx, job_id=job["job_id"], wait_s=2)
    assert value["status"] == "completed" and value["report_status"] == "error"
    assert value["answer"] == "task failed"
    assert seen[0].startswith(original) and "--job " + job["job_id"] in seen[0]
    with ctl.condition:
        assert ctl._turn(job["job_id"])["prompt"] == original
