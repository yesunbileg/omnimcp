"""Project, authentication, concurrency and failure boundaries without real credentials."""

import asyncio
import io
import json
import threading
import time
import urllib.error
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from omnimcp.adapters import build_registry
from omnimcp.adapters import chatgpt as backend
from omnimcp.chatgpt_reports import publish, root_path
from omnimcp.core.engine import Engine
from omnimcp.core.execution import Context
from omnimcp.core.registry import Fault
from omnimcp.core.state import Store

PROJECT = "g-p-fixture"
SECRET = "private-never-return-this"


@pytest.fixture
def session(tmp_path, monkeypatch):
    path = tmp_path / "session.json"
    value = {
        "version": 1,
        "expires_at": time.time() + 500,
        "project_id": PROJECT,
        "headers": {"authorization": SECRET, "openai-sentinel-chat-requirements-token": SECRET},
        "template": {"model": "fixture-model", "gizmo_id": PROJECT},
        "tickets": [
            {
                "expires_at": time.time() + 500,
                "headers": {"openai-sentinel-chat-requirements-token": SECRET + str(i)},
            }
            for i in range(4)
        ],
    }
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    monkeypatch.setenv("OMNIMCP_CHATGPT_SESSION", str(path))
    monkeypatch.delenv("OMNIMCP_READONLY", raising=False)
    monkeypatch.delenv("OMNIMCP_DRYRUN", raising=False)
    return path, value


class FakeNetwork:
    def __init__(self):
        self.calls = []
        self.chats = {}
        self.lock = threading.Lock()
        self.mode = "normal"

    def open(self, request, timeout):
        body = json.loads(request.data) if request.data else None
        path = request.full_url.removeprefix(backend.ORIGIN)
        with self.lock:
            self.calls.append((path, body))
            if path.endswith("/prepare"):
                return io.BytesIO(json.dumps({"conduit_token": SECRET}).encode())
            if path == "/backend-api/f/conversation":
                if self.mode == "http":
                    raise urllib.error.HTTPError(
                        request.full_url, 403, SECRET, {}, io.BytesIO(SECRET.encode())
                    )
                if self.mode == "timeout":
                    raise TimeoutError(SECRET)
                cid = body.get("conversation_id") or str(uuid.uuid4())
                message = body["messages"][0]
                mid = message["id"]
                aid = str(uuid.uuid4())
                prompt = message["content"]["parts"][0]
                if "\n\n---\nRequired local report delivery" in prompt:
                    import re

                    job = re.search(r"--job (j[0-9a-f]{16})", prompt).group(1)
                    publish(
                        root_path(),
                        job,
                        "ok",
                        prompt.split("\n\n---\nRequired local report delivery", 1)[0].encode(),
                    )
                prior = self.chats.get(cid, {}).get("mapping", {})
                mapping = {
                    **prior,
                    mid: {"message": message, "parent": body["parent_message_id"]},
                    aid: {
                        "message": {
                            "id": aid,
                            "author": {"role": "assistant"},
                            "content": {"parts": [prompt]},
                            "recipient": "all",
                            "channel": "final",
                            "end_turn": True,
                            "status": "finished_successfully",
                        },
                        "parent": mid,
                    },
                }
                self.chats[cid] = {
                    "conversation_id": cid,
                    "gizmo_id": PROJECT,
                    "current_node": aid,
                    "mapping": mapping,
                }
                if self.mode == "stale":
                    self.chats[cid]["mapping"][mid]["message"]["id"] = "not-submitted"
                if self.mode == "wrong-project":
                    self.chats[cid]["gizmo_id"] = "g-p-other"
                frame = (
                    {"v": {"conversation_id": cid}, "token": SECRET}
                    if self.mode == "nested"
                    else {"conversation_id": cid, "token": SECRET}
                )
                stream = b"data: " + json.dumps(frame).encode() + b"\n\n"
                if self.mode != "interrupted":
                    stream += b"data: [DONE]\n\n"
                return io.BytesIO(stream)
            cid = path.rsplit("/", 1)[-1]
            return io.BytesIO(json.dumps(self.chats[cid]).encode())


@pytest.fixture
def runtime(session, tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIMCP_AGENT_REPORT_ROOT", str(tmp_path / "reports"))
    network = FakeNetwork()
    monkeypatch.setattr(backend.urllib.request, "build_opener", lambda *args: network)
    store = Store(tmp_path / "store")
    ctx = Context(store)
    yield ctx, network
    store.close()


def test_new_and_continued_turn_use_correct_parent(runtime):
    ctx, network = runtime
    first = backend.run(ctx, "FIRST")
    second = backend.run(ctx, "SECOND", first["conversation_id"])
    assert first["status"] == second["status"] == "ok"
    assert first["stream_done"] and second["stream_done"]
    assert "answer" not in first and "answer" not in second
    assert first["conversation_id"] == second["conversation_id"]
    posts = [body for path, body in network.calls if path == "/backend-api/f/conversation"]
    assert "conversation_id" not in posts[0]
    assert (
        posts[1]["parent_message_id"]
        == network.chats[first["conversation_id"]]["mapping"][second["submitted_message_id"]][
            "parent"
        ]
    )
    assert len([path for path, body in network.calls if body is None]) == 1
    assert SECRET not in json.dumps(first)
    assert all(
        SECRET.encode() not in p.read_bytes() for p in ctx.store.root.rglob("*") if p.is_file()
    )


def test_three_simultaneous_chats_are_isolated(runtime):
    ctx, _ = runtime
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda p: backend.run(ctx, p), ["ONE", "TWO", "THREE"]))
    assert all(r["stream_done"] and "answer" not in r for r in results)
    assert len({r["conversation_id"] for r in results}) == 3


def test_later_user_turn_cannot_replace_our_answer(runtime):
    ctx, network = runtime
    first = backend.run(ctx, "OUR ANSWER")
    later = backend.run(ctx, "LATER ANSWER", first["conversation_id"])
    conversation = network.chats[first["conversation_id"]]
    answer = backend._answer(conversation, first["submitted_message_id"])
    assert answer is None or answer[1] == "OUR ANSWER"
    assert later["stream_done"]


def test_remote_answer_recovery_removed(runtime):
    ctx, network = runtime
    first = backend.run(ctx, "report only")
    assert first["stream_done"]
    assert not hasattr(backend, "recover")
    assert all(body is not None for _, body in network.calls)


def test_no_get_after_submission(runtime, monkeypatch):
    ctx, network = runtime
    original = network.open

    def guarded(request, timeout):
        assert request.data is not None, "Unexpected answer GET"
        return original(request, timeout)

    monkeypatch.setattr(network, "open", guarded)
    result = backend.run(ctx, "one submission")
    assert result["stream_done"]
    assert len([p for p, _ in network.calls if p == "/backend-api/f/conversation"]) == 1


def test_codex_origin_is_rejected_even_with_project_id(runtime):
    ctx, network = runtime
    first = backend.run(ctx, "test")
    network.chats[first["conversation_id"]]["conversation_origin"] = "codex"
    result = backend.run(ctx, "must reject", first["conversation_id"])
    assert result["status"] == "wrong_mode"


@pytest.mark.parametrize(
    "mode,status",
    [
        ("nested", "ok"),
        ("http", "authentication_required"),
        ("timeout", "timeout"),
        ("interrupted", "interrupted"),
        ("wrong-project", "ok"),
        ("stale", "ok"),
    ],
)
def test_errors_are_safe_and_never_repeat_post(runtime, mode, status):
    ctx, network = runtime
    network.mode = mode
    result = backend.run(ctx, "test", timeout_s=1)
    assert result["status"] == status
    assert result["submitted"] is True
    assert SECRET not in json.dumps(result)
    assert len([p for p, _ in network.calls if p == "/backend-api/f/conversation"]) == 1
    if mode not in {"http", "timeout"}:
        assert result["conversation_id"]


def test_existing_project_mismatch_prevents_submission(runtime):
    ctx, network = runtime
    cid = str(uuid.uuid4())
    network.chats[cid] = {"gizmo_id": "g-p-other", "conversation_id": cid}
    assert backend.run(ctx, "do not send", cid)["status"] == "project_mismatch"
    assert len(network.calls) == 1


@pytest.mark.parametrize("case", ["expired", "mode", "missing", "invalid", "symlink"])
def test_authentication_failures_do_not_expose_secrets(session, case):
    path, value = session
    if case == "expired":
        value["expires_at"] = time.time() - 1
        value.pop("tickets")
        path.write_text(json.dumps(value))
    elif case == "mode":
        path.chmod(0o644)
    elif case == "missing":
        path.unlink()
    elif case == "symlink":
        other = path.with_suffix(".real")
        path.rename(other)
        path.symlink_to(other)
    else:
        path.write_text(SECRET)
    with pytest.raises(Fault) as error:
        backend.load_session()
    assert error.value.code == "authentication_required"
    assert SECRET not in str(error.value)


def test_interruption_preserves_submitted_chat(runtime):
    ctx, network = runtime
    network.mode = "interrupted"
    result = backend.run(ctx, "cancel")
    assert result["status"] == "interrupted" and result["conversation_id"]
    assert result["submitted"] is True
    assert all(body is not None for _, body in network.calls)


def test_redirects_are_not_followed():
    assert backend.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other/") is None


def test_tickets_are_consumed_atomically_and_never_reused(session):
    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(lambda _: backend.load_session(consume=True), range(4)))
    tokens = [v["headers"]["openai-sentinel-chat-requirements-token"] for v in values]
    assert len(set(tokens)) == 4
    assert backend.availability()["status"] == "authentication_required"


def test_mcp_and_compact_registration(session, monkeypatch):
    from omnimcp import server

    assert {n for n in build_registry().actions if n.startswith("chatgpt.")} == {
        "chatgpt.agent",
        "chatgpt.send",
        "chatgpt.read",
        "chatgpt.list",
        "chatgpt.cancel",
        "chatgpt.status_agents",
        "chatgpt.wait_any",
        "chatgpt.wait_all",
    }
    monkeypatch.setattr(server, "READONLY", False)
    tools = asyncio.run(server.build_app().list_tools())
    assert next(t for t in tools if t.name == "chatgpt_agent").outputSchema is None
    assert next(t for t in tools if t.name == "agent").outputSchema is None
    monkeypatch.setattr(server, "READONLY", True)
    assert "chatgpt_agent" not in {t.name for t in asyncio.run(server.build_app().list_tools())}


def test_facade_four_actions_and_dryrun(monkeypatch):
    import omnimcp.chatgpt_agent as facade

    calls = []

    def rpc(request):
        calls.append(request)
        return {"status": "queued", "job_id": "fixture"}

    monkeypatch.setattr(facade, "rpc", rpc)
    assert (
        json.loads(facade.chatgpt_agent(action="send", chat="existing", prompt="unchanged"))[
            "job_id"
        ]
        == "fixture"
    )
    assert calls[-1]["params"]["prompt"] == "unchanged"
    assert calls[-1]["action"] == "chatgpt.send" and calls[-1]["background"] is False
    assert json.loads(facade.chatgpt_agent(action="output"))["status"] == "invalid_params"
    monkeypatch.setenv("OMNIMCP_DRYRUN", "1")
    count = len(calls)
    assert json.loads(facade.chatgpt_agent(prompt="hi"))["status"] == "dry_run"
    assert len(calls) == count


def test_core_jobs_retain_results(runtime):
    ctx, _ = runtime
    engine = Engine(build_registry(), ctx.store)
    try:
        result = engine.request(
            {
                "op": "act",
                "action": "chatgpt.agent",
                "background": False,
                "params": {"prompt": "engine", "action": "spawn_agent", "wait_s": 0},
            }
        )
        answer = engine.request(
            {
                "op": "act",
                "action": "chatgpt.read",
                "background": False,
                "params": {"job_id": result["job_id"], "wait_s": 2},
            }
        )
        assert answer["status"] == "completed" and answer["answer"] == "engine"
    finally:
        engine.close()


def test_installed_worker_output_compatibility(runtime, monkeypatch):
    ctx, _ = runtime
    monkeypatch.setattr(ctx.store, "put_output", None, raising=False)
    ref = backend._store_answer(ctx, b"old worker")
    assert ctx.store.read(ref)["data"] == "old worker"


def test_answer_preview_keeps_utf8_boundary_and_full_saved_text(runtime):
    ctx, _ = runtime
    from omnimcp.chatgpt_sessions import Sessions

    control = Sessions(ctx.store)
    prompt = "x" * 8191 + "😀" + " Монгол"
    try:
        job = control.send(ctx, prompt)
        result = control.read(ctx, job_id=job["job_id"], wait_s=2, length=8192)
        assert result["status"] == "completed"
        assert result["answer"] == "x" * 8191
        assert result["answer_bytes"] == len(prompt.encode())
        assert ctx.store.path(result["answer_artifact"]).read_text() == prompt
    finally:
        control.close()


def test_facade_lifecycle_routes_explicitly_without_implicit_spawn(monkeypatch):
    import omnimcp.chatgpt_agent as facade

    monkeypatch.delenv("OMNIMCP_READONLY", raising=False)
    monkeypatch.delenv("OMNIMCP_DRYRUN", raising=False)
    calls = []

    def rpc(request, **kwargs):
        calls.append(request)
        return {"status": "ok", "agent_id": "c_0123456789abcdef"}

    monkeypatch.setattr(facade, "rpc", rpc)
    assert json.loads(facade.chatgpt_agent(prompt="do not spawn"))["status"] == "agent_required"
    assert not calls
    created = json.loads(facade.agent(action="spawn_agent", prompt="first", request_id="one"))
    aid = created["agent_id"]
    assert calls[-1]["params"]["action"] == "spawn_agent"
    facade.chatgpt_agent(action="send_input", agent_id=aid, prompt="second", request_id="two")
    assert calls[-1]["params"]["agent_id"] == aid
    assert calls[-1]["params"]["action"] == "send_input"
    facade.agent(action="list_agents")
    assert calls[-1]["params"]["action"] == "list_agents"
    assert all(call["action"] == "chatgpt.agent" for call in calls)


def test_core_rejects_implicit_new_agent(runtime):
    ctx, network = runtime
    engine = Engine(build_registry(), ctx.store)
    try:
        for action in ("chatgpt.agent", "chatgpt.send"):
            result = engine.request(
                {
                    "op": "act",
                    "action": action,
                    "background": False,
                    "params": {"prompt": "must not create an agent"},
                }
            )
            assert result["status"] == "agent_required"
        result = engine.request(
            {
                "op": "act",
                "action": "chatgpt.agent",
                "background": False,
                "params": {"action": "list_agents"},
            }
        )
        assert result["items"] == []
        assert not network.calls
    finally:
        engine.close()
