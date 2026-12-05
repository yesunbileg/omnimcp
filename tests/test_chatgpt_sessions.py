"""Practical session workflows with controlled remote effects and persistent state."""

import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from omnimcp import chatgpt_sessions as sessions
from omnimcp.chatgpt_reports import publish, root_path
from omnimcp.core.execution import Context
from omnimcp.core.registry import Fault
from omnimcp.core.state import Store


class Remote:
    def __init__(self):
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.release.set()
        self.posts = []
        self.answers = {}
        self.mode = "normal"
        self.recoveries = 0

    def run(self, ctx, prompt, conversation_id="", timeout_s=600):
        ctx.check()
        prompt = prompt.split("\n\n---\nRequired local report delivery", 1)[0]
        cid = conversation_id or str(uuid.uuid4())
        mid = ctx.chatgpt_message_id
        ctx.progress({"submitted": True, "conversation_id": cid, "submitted_message_id": mid})
        with self.lock:
            self.posts.append((cid, mid, prompt))
        while not self.release.is_set():
            ctx.sleep(0.01)
        with self.lock:
            self.answers[mid] = (cid, getattr(self, "answer_override", prompt))
        reply = getattr(self, "answer_override", prompt)
        if self.mode != "missing":
            publish(root_path(), ctx.job_id, "ok", reply.encode())
        if self.mode == "uncertain":
            return {"status": "interrupted", "conversation_id": cid, "submitted": True}
        return {
            "status": "ok",
            "stream_done": True,
            "conversation_id": cid,
            "submitted_message_id": mid,
            "submitted": True,
        }


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-test", "scope"))
    remote = Remote()
    monkeypatch.setattr(sessions.api, "run", remote.run)
    monkeypatch.setenv("OMNIMCP_AGENT_REPORT_ROOT", str(tmp_path / "reports"))
    store = Store(tmp_path / "store")
    ctx = Context(store)
    control = sessions.Sessions(store)
    yield control, ctx, remote
    remote.release.set()
    control.close()
    store.close()


def complete(control, ctx, job):
    value = control.read(ctx, job_id=job["job_id"], wait_s=2)
    assert value["status"] == "completed", value
    return value


def test_named_new_chat_and_followup_preserve_prompt_exactly(fixture):
    control, ctx, remote = fixture
    prompt = "  Монгол prompt\n\n```py\nprint('a')\n```  "
    first = control.send(ctx, prompt, name="review", request_id="first")
    one = complete(control, ctx, first)
    second = control.send(ctx, "өмнөхөөс үргэлжлүүл", chat="review", request_id="second")
    two = complete(control, ctx, second)
    assert one["answer"] == prompt
    assert one["conversation_id"] == two["conversation_id"]
    assert remote.posts[0][2] == prompt
    assert control.read(ctx, chat="review")["job_id"] == second["job_id"]


def test_independent_chats_run_without_resource_gate_but_followups_are_fifo(fixture, monkeypatch):
    import psutil

    def unexpected_resource_sample(*args, **kwargs):
        raise AssertionError("Chat admission must not sample CPU, GPU, RAM or swap")

    for name in ("cpu_percent", "virtual_memory", "swap_memory"):
        monkeypatch.setattr(psutil, name, unexpected_resource_sample)
    control, ctx, remote = fixture
    control.max_active = 32  # Explicit high-concurrency test overrides default 8.
    remote.release.clear()
    count = 24
    jobs = [control.send(ctx, str(i), name="agent-" + str(i)) for i in range(count)]
    deadline = time.monotonic() + 2
    while len(remote.posts) < count and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(remote.posts) == count
    later = control.send(ctx, "later", chat="agent-0")
    assert control.read(ctx, job_id=later["job_id"])["status"] == "queued"
    assert len(remote.posts) == count
    remote.release.set()
    for job in jobs:
        complete(control, ctx, job)
    last = complete(control, ctx, later)
    assert last["conversation_id"] == complete(control, ctx, jobs[0])["conversation_id"]
    assert remote.posts[-1][2] == "later"


def test_same_request_from_concurrent_callers_is_only_posted_once(fixture):
    control, ctx, remote = fixture
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = list(
            pool.map(lambda _: control.send(ctx, "exact", name="once", request_id="same"), range(6))
        )
    assert len({j["job_id"] for j in jobs}) == 1
    complete(control, ctx, jobs[0])
    assert len(remote.posts) == 1
    with pytest.raises(Fault) as error:
        control.send(ctx, "different", name="once", request_id="same")
    assert error.value.code == "request_conflict"


def test_name_conflict_does_not_redirect_to_another_chat(fixture):
    control, ctx, _ = fixture
    complete(control, ctx, control.send(ctx, "first", name="review"))
    with pytest.raises(Fault) as error:
        control.send(ctx, "second", name="review")
    assert error.value.code == "name_conflict"


def test_interrupted_submission_read_stays_unknown_without_second_send(fixture):
    control, ctx, remote = fixture
    remote.mode = "uncertain"
    job = control.send(ctx, "unique", name="recovery")
    result = control.read(ctx, job_id=job["job_id"], wait_s=2)
    assert result["status"] == "unknown" and result["remote_state"] == "unknown"
    assert result["answer"] == "unique"
    assert len(remote.posts) == 1 and remote.recoveries == 0


def test_cancel_queued_never_submits_and_running_reports_remote_uncertainty(fixture):
    control, ctx, remote = fixture
    remote.release.clear()
    first = control.send(ctx, "first", name="busy")
    deadline = time.monotonic() + 2
    while not remote.posts and time.monotonic() < deadline:
        time.sleep(0.01)
    second = control.send(ctx, "never", chat="busy")
    cancelled = control.cancel(ctx, job_id=second["job_id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["remote_stop"] == "not_sent"
    running = control.cancel(ctx, job_id=first["job_id"])
    assert running["remote_stop"] == "unconfirmed"
    remote.release.set()
    control.read(ctx, job_id=first["job_id"], wait_s=0.2)
    assert all(p[2] != "never" for p in remote.posts)


def test_restart_keeps_alias_and_unknown_turn_then_runs_unsent_followup(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-test", "scope"))
    remote = Remote()
    remote.release.clear()
    monkeypatch.setattr(sessions.api, "run", remote.run)
    monkeypatch.setenv("OMNIMCP_AGENT_REPORT_ROOT", str(tmp_path / "reports"))
    store = Store(tmp_path / "persistent")
    old = sessions.Sessions(store)
    ctx = Context(store)
    first = old.send(ctx, "started", name="persist", request_id="original")
    deadline = time.monotonic() + 2
    while not remote.posts and time.monotonic() < deadline:
        time.sleep(0.01)
    queued = old.send(ctx, "queued", chat="persist", request_id="followup")
    old.close()
    store.close()
    assert len(remote.posts) == 1
    cid, mid, prompt = remote.posts[0]
    publish(root_path(), first["job_id"], "ok", prompt.encode())
    remote.release.set()
    store2 = Store(tmp_path / "persistent")
    store2.recover()
    new = sessions.Sessions(store2)
    ctx2 = Context(store2)
    try:
        value = new.read(ctx2, job_id=first["job_id"], wait_s=0)
        assert value["status"] == "unknown" and value["answer"] == "started"
        assert new.read(ctx2, job_id=queued["job_id"])["blocked_by"] == first["job_id"]
        assert len(remote.posts) == 1
        duplicate = new.send(ctx2, "started", name="persist", request_id="original")
        assert duplicate["job_id"] == first["job_id"]
        assert new.list(ctx2)["items"][0]["chat"] == "persist"
    finally:
        new.close()
        store2.close()


def test_utf8_code_and_json_heavy_answers_page_without_loss(fixture):
    control, ctx, remote = fixture
    text = 'Монгол 😀\n```python\nprint("\\\\")\n```\n' * 1300
    # Input is bounded independently from returned remote answers.
    remote_text = text
    remote.answer_override = text
    job = control.send(ctx, "return long answer", name="long")
    value = control.read(ctx, job_id=job["job_id"], wait_s=2, length=37)
    parts = [value["answer"]]
    while value["has_more"]:
        assert len(json.dumps(value, ensure_ascii=False).encode()) <= 14500
        value = control.read(ctx, cursor=value["cursor"], length=37)
        parts.append(value["answer"])
    assert "".join(parts) == remote_text
    assert "�" not in "".join(parts)


def test_cursor_cannot_read_another_project_or_job(fixture, monkeypatch):
    control, ctx, _ = fixture
    job = control.send(ctx, "hello" * 100, name="cursor")
    page = control.read(ctx, job_id=job["job_id"], wait_s=2, length=10)
    other = control.send(ctx, "other", name="different")
    with pytest.raises(Fault):
        control.read(ctx, job_id=other["job_id"], cursor=page["cursor"])
    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-other", "other-scope"))
    with pytest.raises(Fault):
        control.read(ctx, cursor=page["cursor"])


def test_unknown_or_conflicting_targets_fail_before_submission(fixture):
    control, ctx, remote = fixture
    with pytest.raises(Fault):
        control.send(ctx, "test", chat="not-a-chat")
    with pytest.raises(Fault):
        control.send(ctx, "test", chat="https://evil.invalid/c/" + str(uuid.uuid4()))
    assert not remote.posts


def test_local_list_is_explicit_and_paginated(fixture):
    control, ctx, _ = fixture
    for name in ["one", "two", "three"]:
        complete(control, ctx, control.send(ctx, name, name=name))
    page = control.list(ctx, limit=2)
    assert page["source"] == "local" and page["has_more"]
    second = control.list(ctx, limit=2, cursor=page["cursor"])
    assert len(second["items"]) == 1
    assert len({p["chat"] for p in page["items"] + second["items"]}) == 3


def test_expired_answer_is_recovered_by_read_without_reposting(fixture):
    control, ctx, remote = fixture
    job = control.send(ctx, "durable answer", name="expired")
    complete(control, ctx, job)
    with control.condition:
        saved = json.loads(control._turn(job["job_id"])["result"])
    ctx.store.path(saved["answer_artifact"]).unlink()
    value = control.read(ctx, job_id=job["job_id"])
    assert value["status"] == "completed" and value["answer"] == "durable answer"
    assert len(remote.posts) == 1 and remote.recoveries == 0


def test_read_old_project_url_and_continue_it_by_name(fixture, monkeypatch):
    control, ctx, remote = fixture
    cid, mid, aid = (str(uuid.uuid4()) for _ in range(3))
    remote.answers[mid] = (cid, "previous session answer")
    conversation = {
        "conversation_id": cid,
        "gizmo_id": "g-p-test",
        "current_node": aid,
        "mapping": {
            mid: {"message": {"id": mid, "author": {"role": "user"}}, "parent": None},
            aid: {"message": {"id": aid, "author": {"role": "assistant"}}, "parent": mid},
        },
    }
    monkeypatch.setattr(sessions, "_remote", lambda *a, **k: object())
    monkeypatch.setattr(sessions.api, "_conversation", lambda transport, reference: conversation)
    with pytest.raises(Fault) as exc:
        control.read(ctx, chat="https://chatgpt.com/g/g-p-test-agents/c/" + cid)
    assert exc.value.code == "not_found" and not remote.posts
    sent = control.send(ctx, "continue", chat=cid, name="older")
    assert complete(control, ctx, sent)["conversation_id"] == cid
    assert remote.posts[0][0] == cid


def test_remote_project_list_uses_observed_endpoint_and_safe_fields(fixture, monkeypatch):
    control, ctx, _ = fixture
    cid = str(uuid.uuid4())

    class Transport:
        session = {"project_id": "g-p-test"}

        def read_json(self, path):
            assert path.startswith("/backend-api/gizmos/g-p-test/conversations?")
            return {
                "items": [{"id": cid, "title": "old", "private": "never-return"}],
                "cursor": "next",
            }

    monkeypatch.setattr(sessions, "_remote", lambda *a, **k: Transport())
    value = control.list(ctx, source="project")
    assert value["items"][0]["conversation_id"] == cid
    assert value["cursor"] == "next" and value["source"] == "project"
    assert "never-return" not in json.dumps(value)


def test_explicit_retry_of_never_submitted_job_keeps_its_id_and_fifo(fixture, monkeypatch):
    control, ctx, remote = fixture
    count = [0]

    def fail_once(context, prompt, conversation_id="", timeout_s=600):
        count[0] += 1
        if count[0] == 1:
            return {"status": "authentication_required", "submitted": False}
        return remote.run(context, prompt, conversation_id, timeout_s)

    monkeypatch.setattr(sessions.api, "run", fail_once)
    first = control.send(ctx, "first", name="retry", request_id="stable")
    assert control.read(ctx, job_id=first["job_id"], wait_s=2)["status"] == "needs_login"
    later = control.send(ctx, "later", chat="retry")
    blocked = control.read(ctx, job_id=later["job_id"])
    assert blocked["status"] == "queued" and blocked["blocked_by"] == first["job_id"]
    retried = control.send(ctx, "first", name="retry", request_id="stable")
    assert retried["job_id"] == first["job_id"] and retried["resumed"]
    complete(control, ctx, retried)
    complete(control, ctx, later)
    assert [p[2] for p in remote.posts] == ["first", "later"]


def test_read_latest_followup_recovers_unknown_predecessor_without_replay(fixture):
    control, ctx, remote = fixture
    remote.mode = "uncertain"
    first = control.send(ctx, "first", name="unknown-first", request_id="uncertain")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with control.condition:
            state = control._turn(first["job_id"])["state"]
        if state == "unknown":
            break
        time.sleep(0.01)
    same = control.send(ctx, "first", name="unknown-first", request_id="uncertain")
    assert same["job_id"] == first["job_id"] and len(remote.posts) == 1
    remote.mode = "normal"
    later = control.send(ctx, "later", chat="unknown-first")
    control.read(ctx, chat="unknown-first", wait_s=1)
    assert control.read(ctx, job_id=later["job_id"])["blocked_by"] == first["job_id"]
    assert [p[2] for p in remote.posts] == ["first"]


@pytest.mark.parametrize(
    "value",
    [
        {"job": [], "offset": 0, "sha256": "hash"},
        {"job": "job", "offset": True, "sha256": "hash"},
        {"job": "job", "offset": -1, "sha256": "hash"},
        {"job": "job", "offset": 0, "sha256": []},
    ],
)
def test_malformed_cursor_is_rejected_before_job_lookup(fixture, value):
    import base64

    control, ctx, remote = fixture
    cursor = base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
    with pytest.raises(Fault) as error:
        control.read(ctx, cursor=cursor)
    assert error.value.code == "invalid_params"
    assert not remote.posts


def test_local_read_deadline_respects_wait_budget(fixture):
    control, ctx, remote = fixture
    remote.release.clear()
    job = control.send(ctx, "held")
    start = time.monotonic()
    assert control.read(ctx, job_id=job["job_id"], wait_s=0.05)["status"] == "running"
    assert time.monotonic() - start < 0.5
    remote.release.set()
    complete(control, ctx, job)


def test_agent_requires_explicit_spawn_and_reuses_identity(fixture):
    control, ctx, remote = fixture
    with pytest.raises(Fault) as exc:
        control.agent(ctx, prompt="accidental", wait_s=0)
    assert exc.value.code == "agent_required"
    assert not control.agent(ctx, action="list_agents")["items"]
    assert not remote.posts
    first = control.agent(
        ctx, action="spawn_agent", name="backend", prompt="first", request_id="spawn-1", wait_s=2
    )
    aid = first["agent_id"]
    assert first["status"] == "completed" and aid.startswith("c_")
    duplicate = control.agent(
        ctx, action="spawn_agent", name="backend", prompt="first", request_id="spawn-1", wait_s=2
    )
    assert duplicate["job_id"] == first["job_id"]
    assert duplicate["agent_id"] == aid
    jobs = [first["job_id"]]
    for index in range(3):
        reply = control.agent(
            ctx,
            action="send_input",
            agent_id=aid,
            prompt=f"followup {index}",
            request_id=f"followup-{index}",
            wait_s=2,
        )
        assert reply["status"] == "completed" and reply["agent_id"] == aid
        assert reply["conversation_id"] == first["conversation_id"]
        jobs.append(reply["job_id"])
    assert len(set(jobs)) == 4
    assert len(remote.posts) == 4 and len({post[0] for post in remote.posts}) == 1
    assert len(control.agent(ctx, action="list_agents")["items"]) == 1
    assert control.agent(ctx, action="wait_agent", agent_id=aid)["job_id"] == jobs[-1]
    assert control.agent(ctx, action="wait_agent", job_id=jobs[0])["answer"] == "first"
    assert len(remote.posts) == 4


def test_agent_closed_state_persists_restart_and_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-test", "scope"))
    remote = Remote()
    monkeypatch.setattr(sessions.api, "run", remote.run)
    monkeypatch.setenv("OMNIMCP_AGENT_REPORT_ROOT", str(tmp_path / "reports"))
    for attempt in range(2):
        store = Store(tmp_path / "store")
        ctl = sessions.Sessions(store)
        ctx = Context(store)
        try:
            if attempt == 0:
                first = ctl.agent(ctx, action="spawn_agent", prompt="first", wait_s=2)
                aid = first["agent_id"]
                closed = ctl.agent(ctx, action="close_agent", agent_id=aid)
                assert closed["agent_state"] == "closed"
                assert closed["remote_stop"] == "not_requested"
            else:
                item = ctl.agent(ctx, action="list_agents")["items"][0]
                assert item["agent_id"] == aid and item["agent_state"] == "closed"
                refused = ctl.agent(ctx, action="send_input", agent_id=aid, prompt="no", wait_s=0)
                assert refused["status"] == "agent_closed"
                assert len(remote.posts) == 1
                resumed = ctl.agent(ctx, action="resume_agent", agent_id=aid)
                assert resumed["agent_state"] == "open"
                assert len(remote.posts) == 1
                reply = ctl.agent(ctx, agent_id=aid, prompt="after restart", wait_s=2)
                assert reply["agent_id"] == aid and reply["status"] == "completed"
                assert reply["conversation_id"] == first["conversation_id"]
        finally:
            ctl.close()
            store.close()
    assert len(remote.posts) == 2 and len({p[0] for p in remote.posts}) == 1


def test_agent_busy_and_cross_scope_rejected(fixture, monkeypatch):
    ctl, ctx, remote = fixture
    remote.release.clear()
    first = ctl.agent(ctx, action="spawn_agent", prompt="running", wait_s=0)
    aid = first["agent_id"]
    try:
        with pytest.raises(Fault) as exc:
            ctl.agent(ctx, action="close_agent", agent_id=aid)
        assert exc.value.code == "agent_busy"
        monkeypatch.setattr(sessions, "_identity", lambda: ("g-other", "other"))
        assert not ctl.agent(ctx, action="list_agents")["items"]
        with pytest.raises(Fault) as exc:
            ctl.agent(ctx, action="send_input", agent_id=aid, prompt="wrong scope")
        assert exc.value.code == "not_found"
        with pytest.raises(Fault):
            ctl.agent(ctx, action="wait_agent", job_id=first["job_id"], wait_s=0)
    finally:
        monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-test", "scope"))
        remote.release.set()
    assert (
        ctl.agent(ctx, action="wait_agent", job_id=first["job_id"], wait_s=2)["status"]
        == "completed"
    )
    assert len(remote.posts) == 1


def test_agent_migration_preserves_legacy_chat_identity(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-test", "scope"))
    remote = Remote()
    monkeypatch.setattr(sessions.api, "run", remote.run)
    monkeypatch.setenv("OMNIMCP_AGENT_REPORT_ROOT", str(tmp_path / "reports"))
    store = Store(tmp_path / "store")
    path = store.root / "chatgpt.sqlite3"
    aid = "c_0123456789abcdef"
    cid = str(uuid.uuid4())
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE chats(
            id TEXT PRIMARY KEY,scope TEXT NOT NULL,name TEXT,conversation_id TEXT,
            created REAL NOT NULL,updated REAL NOT NULL)""")
        db.execute(
            "INSERT INTO chats VALUES(?,?,?,?,?,?)", (aid, "scope", "previous", cid, 1.0, 1.0)
        )
    path.chmod(0o600)
    ctl = sessions.Sessions(store)
    ctx = Context(store)
    try:
        item = ctl.agent(ctx, action="list_agents")["items"][0]
        assert item["agent_id"] == aid and item["conversation_id"] == cid
        assert item["agent_state"] == "open"
        result = ctl.agent(
            ctx,
            action="send_input",
            agent_id=aid,
            prompt="continue legacy",
            request_id="legacy-continue",
            wait_s=2,
        )
        assert result["status"] == "completed" and result["agent_id"] == aid
        assert result["conversation_id"] == cid
        assert len(ctl.agent(ctx, action="list_agents")["items"]) == 1
        assert len(remote.posts) == 1 and remote.posts[0][0] == cid
    finally:
        ctl.close()
        store.close()
