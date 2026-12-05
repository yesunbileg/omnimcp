"""Local-only tests for durable multi-agent orchestration (no ChatGPT POSTs)."""

import json
import threading
import uuid

import pytest

from omnimcp import chatgpt_sessions as sessions
from omnimcp.chatgpt_reports import publish, root_path
from omnimcp.core.execution import Context
from omnimcp.core.registry import Fault
from omnimcp.core.state import Store


class FakeRemote:
    def __init__(self):
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.calls = []
        self.active = 0
        self.peak = 0
        self.report_status = "ok"
        self.uncertain = False

    def run(self, ctx, prompt, conversation_id="", timeout_s=600):
        cid = conversation_id or str(uuid.uuid4())
        ctx.progress({"submitted": True, "conversation_id": cid})
        with self.lock:
            self.calls.append((ctx.job_id, cid))
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            while not self.release.wait(0.01):
                ctx.check()
            publish(root_path(), ctx.job_id, self.report_status, b"synthetic-only report")
            if self.uncertain:
                return {"status": "interrupted", "submitted": True, "conversation_id": cid}
            return {"status": "ok", "submitted": True, "stream_done": True, "conversation_id": cid}
        finally:
            with self.lock:
                self.active -= 1


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-fake", "scope-a"))
    monkeypatch.setenv("OMNIMCP_AGENT_MAX_ACTIVE", "2")
    monkeypatch.setenv("OMNIMCP_AGENT_REPORT_ROOT", str(tmp_path / "reports"))
    remote = FakeRemote()
    monkeypatch.setattr(sessions.api, "run", remote.run)
    store = Store(tmp_path / "store")
    control = sessions.Sessions(store)
    ctx = Context(store)
    try:
        yield control, ctx, remote, monkeypatch
    finally:
        remote.release.set()
        control.close()
        store.close()


def test_five_agents_are_bounded_without_losing_queue(rig):
    ctl, ctx, remote, _ = rig
    jobs = [
        ctl.agent(ctx, action="spawn_agent", name=f"agent-{i}", prompt=f"synthetic-{i}", wait_s=0)
        for i in range(5)
    ]
    assert len({j["agent_id"] for j in jobs}) == 5
    assert len({j["job_id"] for j in jobs}) == 5
    assert [j["status"] for j in jobs].count("queued") >= 3
    assert remote.peak <= 2
    status = ctl.agent(ctx, action="status_agents")
    assert status["active_limit"] == 2
    assert status["counts"]["queued"] == 3
    assert status["counts"]["running"] == 2
    remote.release.set()
    result = ctl.agent(ctx, action="wait_all", job_ids=[j["job_id"] for j in jobs], wait_s=5)
    assert result["all_settled_or_blocked"]
    assert result["pending_count"] == 0
    assert all(item["status"] == "completed" for item in result["items"])
    assert len(remote.calls) == 5
    assert remote.peak <= 2


def test_wait_any_is_local_and_never_resends(rig):
    ctl, ctx, remote, _ = rig
    jobs = [
        ctl.agent(ctx, action="spawn_agent", prompt=f"no-network-{i}", wait_s=0) for i in range(2)
    ]
    ids = [j["job_id"] for j in jobs]
    first = ctl.agent(ctx, action="wait_any", job_ids=ids, wait_s=0)
    assert first["status"] == "ok" and first["pending_count"] == 2
    assert first["items"] == []
    remote.release.set()
    done = ctl.agent(ctx, action="wait_any", job_ids=ids, wait_s=5)
    assert done["ready_count"] >= 1
    assert done["items"][0]["status"] == "completed"
    assert done["items"][0]["task_status"] == "reported_ok_unverified"
    all_done = ctl.agent(ctx, action="wait_all", job_ids=ids, wait_s=5)
    assert all_done["all_settled_or_blocked"]
    assert len(remote.calls) == 2


def test_uncertain_post_is_not_retried_or_marked_success(rig):
    ctl, ctx, remote, _ = rig
    remote.uncertain = True
    job = ctl.agent(ctx, action="spawn_agent", prompt="uncertain", wait_s=0)
    remote.release.set()
    value = ctl.agent(ctx, action="wait_any", job_ids=[job["job_id"]], wait_s=5)
    assert value["items"][0]["status"] == "unknown"
    assert value["items"][0]["report_received"]
    assert not value["items"][0]["stream_confirmed"]
    assert value["items"][0]["task_status"] == "reported_ok_unverified"
    again = ctl.agent(ctx, action="wait_any", job_ids=[job["job_id"]], wait_s=0)
    assert again["items"][0]["status"] == "unknown"
    assert len(remote.calls) == 1


def test_error_report_is_not_task_success(rig):
    ctl, ctx, remote, _ = rig
    remote.report_status = "error"
    job = ctl.agent(ctx, action="spawn_agent", prompt="reported-error", wait_s=0)
    remote.release.set()
    result = ctl.agent(ctx, action="wait_all", job_ids=[job["job_id"]], wait_s=5)
    assert result["items"][0]["status"] == "completed"
    assert result["items"][0]["task_status"] == "reported_error"
    assert result["items"][0]["delivery_status"] == "confirmed"


def test_unknown_blocker_visible_in_status(rig):
    ctl, ctx, remote, _ = rig
    remote.uncertain = True
    first = ctl.agent(ctx, action="spawn_agent", name="blocked", prompt="before", wait_s=0)
    remote.release.set()
    ctl.agent(ctx, action="wait_all", job_ids=[first["job_id"]], wait_s=5)
    after = ctl.agent(
        ctx, action="send_input", agent_id=first["agent_id"], prompt="after", wait_s=0
    )
    assert after["status"] == "queued"
    status = ctl.agent(ctx, action="status_agents")
    assert any(i.get("blocked_by") == first["job_id"] for i in status["items"])
    waiting = ctl.agent(ctx, action="wait_any", job_ids=[after["job_id"]], wait_s=0)
    assert waiting["items"][0]["status"] == "queued"
    assert waiting["items"][0]["blocked_by"] == first["job_id"]
    assert len(remote.calls) == 1


def test_reject_duplicate_cross_scope_and_bad_ids(rig):
    ctl, ctx, remote, monkeypatch = rig
    job = ctl.agent(ctx, action="spawn_agent", prompt="isolation", wait_s=0)
    jid = job["job_id"]
    with pytest.raises(Fault) as err:
        ctl.wait_many(ctx, [jid, jid])
    assert err.value.code == "invalid_params"
    with pytest.raises(Fault) as err:
        ctl.wait_many(ctx, ["../reports"])
    assert err.value.code == "invalid_params"
    monkeypatch.setattr(sessions, "_identity", lambda: ("g-p-other", "scope-b"))
    with pytest.raises(Fault) as err:
        ctl.wait_many(ctx, [jid])
    assert err.value.code == "not_found"
    assert ctl.status_agents()["counts"] == {}
    remote.release.set()


def test_status_does_not_expose_prompt_text(rig):
    ctl, ctx, remote, _ = rig
    secret = "nonsecret-synthetic-prompt-preview-should-not-be-in-status"
    ctl.agent(ctx, action="spawn_agent", prompt=secret, wait_s=0)
    assert secret not in json.dumps(ctl.status_agents())
    remote.release.set()


@pytest.mark.parametrize("limit", ["0", "-2", "129", "garbage"])
def test_invalid_config_refuses_silent_unbounded_work(tmp_path, monkeypatch, limit):
    monkeypatch.setenv("OMNIMCP_AGENT_MAX_ACTIVE", limit)
    store = Store(tmp_path / "store")
    with pytest.raises(Fault) as err:
        sessions.Sessions(store)
    assert err.value.code == "invalid_params"
    store.close()


def test_historical_unknown_does_not_exhaust_pending_admission(rig):
    ctl, ctx, remote, _ = rig
    chat_id = "c_ffffffffffffffff"
    now = 100.0
    with ctl.condition:
        ctl.db.execute(
            "INSERT INTO chats(id,scope,name,created,updated) VALUES(?,?,?,?,?)",
            (chat_id, "scope-a", "synthetic-history", now, now),
        )
        ctl.db.executemany(
            "INSERT INTO turns(job_id,scope,chat_id,request_id,fingerprint,"
            "prompt,timeout,message_id,state,phase,created,updated,attempted)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    f"j{i:016x}",
                    "scope-a",
                    chat_id,
                    f"historical-{i}",
                    "fake",
                    "synthetic",
                    600,
                    str(uuid.uuid4()),
                    "unknown",
                    "unknown",
                    now,
                    now,
                    1,
                )
                for i in range(256)
            ],
        )
        ctl.db.commit()
    job = ctl.agent(ctx, action="spawn_agent", name="fresh", prompt="safe-new", wait_s=0)
    assert job["status"] in {"running", "queued"}
    assert ctl.status_agents()["counts"]["unknown"] == 256
    remote.release.set()
    done = ctl.agent(ctx, action="wait_all", job_ids=[job["job_id"]], wait_s=5)
    assert done["items"][0]["status"] == "completed"


def test_compact_orchestrator_actions_registered_readonly():
    from omnimcp.adapters import build_registry

    registry = build_registry()
    for name in ("chatgpt.status_agents", "chatgpt.wait_any", "chatgpt.wait_all"):
        action = registry.get(name)
        assert action.readonly
    parsed = registry.get("chatgpt.wait_any").validate(
        {"job_ids": ["j1234567890abcdef"], "wait_s": 0}
    )
    assert parsed["job_ids"] == ["j1234567890abcdef"]
    with pytest.raises(Fault) as err:
        registry.get("chatgpt.wait_any").validate({"job_ids": "not-a-list"})
    assert err.value.code == "invalid_params"
