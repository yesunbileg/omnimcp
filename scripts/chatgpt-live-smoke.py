"""Live four-action acceptance: three named chats, FIFO followup, existing chat,
idempotency, Project listing, restart, normal MCP and a real terminal command.
No browser is launched. This explicitly sends harmless test prompts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

AUDIT = """
import json, os, pathlib, runpy, sys
output=pathlib.Path(os.environ['OMNIMCP_ACCEPTANCE_SPAWN_AUDIT'])
def audit(event,args):
    if event!='subprocess.Popen':return
    name=pathlib.Path(str(args[0])).name
    forbidden=any(x in name.lower() for x in
        ['brave','chrome','chromium','firefox','playwriter','playwright'])
    with output.open('a') as stream:
        stream.write(json.dumps({'executable':name,'browser_rejected':forbidden})+'\\n')
    if forbidden:raise RuntimeError('Acceptance forbids browser launch.')
sys.addaudithook(audit)
runpy.run_module('omnimcp.core.worker',run_name='__main__')
"""


async def exercise(env, restart, prior_chat=""):
    nonce = uuid.uuid4().hex[:10]
    markers = [f"BRIDGE_{nonce}", f"SECOND_{nonce}", f"THIRD_{nonce}"]
    memory = f"ORANGE_{nonce}"
    names = ["terminal-" + nonce, "review-" + nonce, "test-" + nonce]
    prompts = [
        "Integration test. Use Universal Developer run_command to execute exactly "
        f"printf '{markers[0]}'. Return actual stdout and exit code. Do not modify files. "
        "On an initialization error, call machine_status and retry the command once.",
        f"Remember the name {memory}. Reply only {markers[1]}.",
        f"Reply only {markers[2]}.",
    ]
    server = StdioServerParameters(command=sys.executable, args=["-m", "omnimcp"], env=env)
    async with stdio_client(server) as (r, w), ClientSession(r, w) as client:
        await client.initialize()
        tools = (await client.list_tools()).tools
        tool = next(t for t in tools if t.name == "chatgpt_agent")
        assert set(tool.inputSchema["properties"]["action"]["enum"]) == {
            "send",
            "read",
            "list",
            "cancel",
        }

        async def call(**args):
            value = await client.call_tool("chatgpt_agent", args)
            assert not value.isError
            return json.loads(next(c.text for c in value.content if c.type == "text"))

        async def done(job):
            deadline = time.monotonic() + 360
            while time.monotonic() < deadline:
                value = await call(action="read", job_id=job["job_id"], wait_s=20)
                if value.get("status") == "completed":
                    return value
                if value.get("status") not in {"queued", "running", "unknown", "blocked"}:
                    raise AssertionError(value)
            raise TimeoutError("Live turn did not complete.")

        jobs = await asyncio.gather(
            *(
                call(
                    action="send", name=n, prompt=p, request_id=nonce + "-" + str(i), timeout_s=300
                )
                for i, (n, p) in enumerate(zip(names, prompts, strict=True))
            )
        )
        duplicate = await call(
            action="send", name=names[0], prompt=prompts[0], request_id=nonce + "-0", timeout_s=300
        )
        assert duplicate["job_id"] == jobs[0]["job_id"] and duplicate["reused"]
        follow = await call(
            action="send",
            chat=names[1],
            prompt="What name did I ask you to remember? Reply only the name.",
            request_id=nonce + "-follow",
        )
        print(
            json.dumps(
                {
                    "phase": "queued",
                    "job_ids": [j["job_id"] for j in jobs],
                    "followup_status": follow["status"],
                }
            ),
            flush=True,
        )
        answers = await asyncio.gather(*(done(job) for job in jobs))
        assert len({v["conversation_id"] for v in answers}) == 3
        for marker, answer in zip(markers, answers, strict=True):
            assert marker in answer["answer"]
        continuation = await done(follow)
        assert continuation["conversation_id"] == answers[1]["conversation_id"]
        assert continuation["answer"].strip() == memory
        print(json.dumps({"phase": "three_chats_and_fifo", "status": "ok"}), flush=True)

        local = await call(action="list")
        assert set(names) <= {item["chat"] for item in local["items"]}
        project = await call(action="list", source="project", limit=20)
        assert project["status"] == "ok" and project["source"] == "project"
        assert {a["conversation_id"] for a in answers} <= {
            i["conversation_id"] for i in project["items"]
        }

        older = None
        if prior_chat:
            old = await call(action="read", chat="https://chatgpt.com/c/" + prior_chat, wait_s=20)
            if old.get("status") != "completed":
                old = await done(old)
            assert old["conversation_id"] == prior_chat
            resumed = await call(
                action="send",
                chat=prior_chat,
                name="previous-" + nonce,
                prompt="Existing-session continuity test. Reply only OLD_" + nonce,
                request_id=nonce + "-old",
            )
            older = await done(resumed)
            assert (
                older["conversation_id"] == prior_chat and older["answer"].strip() == "OLD_" + nonce
            )

        await asyncio.to_thread(restart)
        restored = None
        for _ in range(100):
            restored = await call(action="list")
            if restored.get("status") == "ok":
                break
            await asyncio.sleep(0.1)
        assert set(names) <= {i["chat"] for i in restored["items"]}
        after_restart = await call(
            action="send",
            chat=names[1],
            prompt="After restart, what name did I ask you to remember? Reply only it.",
            request_id=nonce + "-restart",
        )
        restarted = await done(after_restart)
        assert restarted["answer"].strip() == memory
        assert restarted["conversation_id"] == answers[1]["conversation_id"]

        history_setting = os.environ.get("OMNIMCP_CHATGPT_BRIDGE_HISTORY")
        if not history_setting:
            raise RuntimeError("Set OMNIMCP_CHATGPT_BRIDGE_HISTORY to the authorized bridge log.")
        history = Path(history_setting)
        proof = None
        for line in history.open():
            if markers[0] in line:
                record = json.loads(line)
                if (
                    record.get("tool") == "run_command"
                    and record.get("status") == "succeeded"
                    and record.get("diagnostics", {}).get("exitCode") == 0
                ):
                    proof = {
                        "tool": "run_command",
                        "status": "succeeded",
                        "exit_code": 0,
                        "at": record.get("at"),
                    }
        assert proof, "No matching successful terminal call in independent history."
        return {
            "status": "ok",
            "actions": ["send", "read", "list", "cancel"],
            "three_chats": answers,
            "followup": continuation,
            "followup_initial_status": follow["status"],
            "idempotent_request_reused": True,
            "local_names_restored": True,
            "project_list_verified": True,
            "previous_session": older,
            "after_restart": restarted,
            "bridge_proof": proof,
            "browser_started": False,
        }


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed", action="store_true")
    parser.add_argument("--prior-chat", default="")
    parser.add_argument(
        "--report", type=Path, default=root / "docs/evidence/2026-11-30-chatgpt-sessions-live.json"
    )
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="chatgpt-sessions-live-") as directory:
        env = {
            **os.environ,
            "PYTHONPATH": str(root / "src"),
            "OMNIMCP_SOCKET": str(Path(directory) / "worker.sock"),
            "OMNIMCP_STATE_DIR": str(Path(directory) / "state"),
            "OMNIMCP_PROFILE": "legacy",
            "OMNIMCP_ACCEPTANCE_SPAWN_AUDIT": str(Path(directory) / "spawns.jsonl"),
        }
        if options.installed:
            env.pop("PYTHONPATH", None)
        workers = []

        def start():
            worker = subprocess.Popen(
                [sys.executable, "-c", AUDIT], env=env, stdout=subprocess.DEVNULL
            )
            workers.append(worker)
            deadline = time.monotonic() + 15
            while not Path(env["OMNIMCP_SOCKET"]).exists():
                if worker.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("Private worker did not start.")
                time.sleep(0.05)
            return worker

        current = [start()]

        def restart():
            current[0].terminate()
            current[0].wait(timeout=30)
            current[0] = start()

        try:
            report = asyncio.run(exercise(env, restart, options.prior_chat))
            spawns = [
                json.loads(line)
                for line in Path(env["OMNIMCP_ACCEPTANCE_SPAWN_AUDIT"]).read_text().splitlines()
            ]
            assert not any(v["browser_rejected"] for v in spawns)
            assert sum(v["executable"] == "prlimit" for v in spawns) >= 5
            report.update(installed_package=options.installed, runtime_spawn_audit=spawns)
            options.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            print(json.dumps({"status": "ok", "report": str(options.report)}), flush=True)
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
