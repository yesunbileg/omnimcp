"""Gateway MCP round trips with an isolated worker and real subprocesses."""

import asyncio
import json
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_worker import Worker, wait_job


@pytest.fixture
def worker(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    value = Worker(tmp_path)
    monkeypatch.setenv("OMNIMCP_SOCKET", value.env["OMNIMCP_SOCKET"])
    try:
        yield value
    finally:
        value.stop()


def run_client(candidate, scenario, **flags):
    async def run():
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "omnimcp", "serve", "--profile", "gateway"],
            env={**candidate.env, **flags},
        )
        async with stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def call(name, **args):
                reply = await session.call_tool(name, args)
                assert not reply.isError, reply.content
                assert len(reply.content) == 1 and reply.structuredContent is None
                assert len(reply.content[0].text.encode()) <= 16 * 1024
                return json.loads(reply.content[0].text)

            async def execute(op, **args):
                return await call("execute_script", op=op, **args)

            return await scenario(session, call, execute)

    return asyncio.run(run())


def test_discovery_workflow_reference_and_fail_stop(worker, tmp_path):
    target = tmp_path / "text"
    target.write_text("before")

    async def scenario(session, call, execute):
        listed = await session.list_tools()
        assert [tool.name for tool in listed.tools] == ["discover_tools", "execute_script"]
        page = await call("discover_tools")
        assert len(page["items"]) == 5 and page["next"] == 5
        assert all("parameters" not in item for item in page["items"])
        exact = await call("discover_tools", query="file.write")
        assert "expected_revision" in exact["parameters"]["required"]
        reply = await execute(
            "workflow",
            steps=[
                {"id": "before", "action": "file.read", "params": {"path": str(target)}},
                {
                    "id": "write",
                    "action": "file.write",
                    "params": {
                        "path": str(target),
                        "text": "after",
                        "expected_revision": {"$ref": "before.revision"},
                    },
                },
                {
                    "id": "check",
                    "action": "file.read",
                    "params": {"path": str(target)},
                    "assert": {"path": "text", "equals": "unexpected"},
                },
                {"id": "skipped", "action": "file.read", "params": {"path": str(target)}},
            ],
            wait_s=3,
        )
        assert reply["status"] == "failed", reply
        result = reply["result"]
        assert result["status"] == "verification_failed" and result["stopped_at"] == "check"
        assert result["completed_steps"] == ["before", "write", "check"]
        assert "skipped" not in result["steps"]
        assert target.read_text() == "after"
        bad = await session.call_tool("execute_script", {"op": "workflow", "wait_s": 10.1})
        assert bad.isError

    run_client(worker, scenario)


def test_job_wait_cancel_events_and_artifact(worker):
    async def scenario(_, call, execute):
        reply = await execute(
            "act",
            action="command.exec",
            wait_s=0.03,
            params={
                "argv": [sys.executable, "-u", "-c", "import time; print('alive'); time.sleep(20)"]
            },
        )
        assert reply["status"] in {"queued", "running"}
        ref = reply["job_id"]
        for _ in range(150):
            state = await execute("job", job_id=ref)
            output = (state.get("progress") or {}).get("output")
            if output and (await execute("artifact", ref=output))["data"] == "alive\n":
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError(state)
        assert (await execute("job", job_id=ref, cancel=True))["status"] == "cancellation_requested"
        assert wait_job(ref)["status"] == "cancelled"
        assert any(
            event["job_id"] == ref for event in (await execute("events", kind="job"))["items"]
        )

    run_client(worker, scenario)


def test_job_guards_are_preserved(worker, tmp_path):
    target = tmp_path / "guard"

    async def readonly(session, call, execute):
        assert len((await session.list_tools()).tools) == 2
        assert (await call("discover_tools", action="command.exec"))[
            "status"
        ] == "permission_required"
        for op, arguments in (
            ("act", {"action": "command.exec", "params": {"argv": ["true"]}}),
            ("job", {"job_id": "j123", "cancel": True}),
            ("workflow", {"steps": [{"id": "x", "action": "system.snapshot"}]}),
        ):
            assert (await execute(op, **arguments))["status"] == "permission_required"

    async def dryrun(_, call, execute):
        job = await execute(
            "act",
            action="command.exec",
            wait_s=2,
            params={"argv": [sys.executable, "-c", f"open({str(target)!r}, 'w').close()"]},
        )
        assert job["result"]["status"] == "dry_run" and not target.exists()

    run_client(worker, readonly, OMNIMCP_READONLY="1")
    run_client(worker, dryrun, OMNIMCP_DRYRUN="1")


def test_worker_loss_retains_workflow_checkpoint(worker, tmp_path):
    target = tmp_path / "file"
    target.write_text("hello")

    async def launch(_, call, execute):
        result = await execute(
            "workflow",
            steps=[
                {"id": "read", "action": "file.read", "params": {"path": str(target)}},
                {"id": "wait", "action": "event.wait", "params": {"since": 10**9, "timeout_s": 30}},
            ],
        )
        ref = result["job_id"]
        for _ in range(100):
            progress = (await execute("job", job_id=ref)).get("progress") or {}
            if progress.get("step") == "wait":
                return ref
            await asyncio.sleep(0.02)
        raise AssertionError("workflow never reached the wait step")

    ref = run_client(worker, launch)
    worker.proc.kill()
    worker.proc.wait(timeout=5)
    worker.start()

    async def recovered(_, call, execute):
        result = await execute("job", job_id=ref)
        assert result["status"] == "interrupted"
        assert result["result"]["stopped_at"] == "wait"
        assert result["result"]["completed_steps"] == ["read"]

    run_client(worker, recovered)


def test_terminal_drains_after_reaching_the_line_limit(worker, tmp_path):
    marker = tmp_path / "drained"
    code = (
        "import sys; from pathlib import Path; "
        "sys.stdout.write('line\\n' * 40000); sys.stdout.flush(); "
        f"Path({str(marker)!r}).touch()"
    )

    async def scenario(_, call, execute):
        job = await execute(
            "act", action="pty.start", params={"argv": [sys.executable, "-c", code]}, wait_s=3
        )
        ref = job["result"]["ref"]
        for _ in range(150):
            status = await execute("observe", action="pty.status", params={"ref": ref})
            if status["state"] == "exited" and status["truncated"]:
                break
            await asyncio.sleep(0.02)
        assert status["exit_code"] == 0 and marker.is_file()
        output = await execute("artifact", ref=status["output"])
        assert output["data"].count("\n") == 1000 and output["next"] is None

    run_client(worker, scenario)
