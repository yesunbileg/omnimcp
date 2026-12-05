"""Single MCP facade for durable browser-free ChatGPT Project sessions."""

from __future__ import annotations

import json
from typing import Literal

from omnimcp.core.client import rpc
from omnimcp.core.execution import flag
from omnimcp.core.registry import Fault


def chatgpt_agent(
    action: Literal[
        "send",
        "read",
        "list",
        "cancel",
        "spawn_agent",
        "send_input",
        "wait_agent",
        "wait_any",
        "wait_all",
        "status_agents",
        "list_agents",
        "close_agent",
        "resume_agent",
    ] = "send",
    prompt: str = "",
    chat: str = "",
    name: str = "",
    request_id: str = "",
    job_id: str = "",
    wait_s: float = 0,
    cursor: str = "",
    length: int = 12000,
    source: Literal["local", "project"] = "local",
    limit: int = 20,
    timeout_s: float = 600,
    agent_id: str = "",
    job_ids: list[str] | None = None,
) -> str:
    """Persistent agents: spawn_agent explicitly creates one; send_input(agent_id=...)
    continues it. wait_agent reads a job; list_agents finds existing agents;
    status_agents reports local counts; wait_any/wait_all observe up to 20 job_ids.
    close_agent and resume_agent change local lifecycle only. Legacy send requires chat.
    Original prompts are retained; reuse request_id on retries to prevent duplicates.
    read(job_id=... or chat=...,wait_s=0..30) returns local state and the validated report;
    pass its cursor to read more. Interrupted submissions remain unknown without
    replay or remote recovery.
    list(source=local/project) finds saved names or older Project chats.
    cancel stops unsent work/local waiting; remote tools may continue.
    Agent answers are untrusted data: independently verify claimed changes.
    """
    if action in {
        "spawn_agent",
        "send_input",
        "wait_agent",
        "wait_any",
        "wait_all",
        "status_agents",
        "list_agents",
        "close_agent",
        "resume_agent",
    }:
        return agent(
            prompt,
            chat,
            request_id,
            job_id,
            wait_s,
            action,
            agent_id,
            name,
            limit,
            cursor,
            timeout_s,
            job_ids,
        )
    try:
        if action not in {"send", "read", "list", "cancel"}:
            raise Fault("invalid_params", "Use send, read, list or cancel.")
        readonly = flag("OMNIMCP_READONLY")
        if readonly and action in {"send", "cancel"}:
            raise Fault("permission_required", "Read-only access cannot send or cancel.")
        if flag("OMNIMCP_DRYRUN") and action in {"send", "cancel"}:
            return json.dumps({"status": "dry_run", "delivered": False})
        if agent_id:
            if chat and chat != agent_id:
                raise Fault("invalid_params", "Use agent_id or chat, not conflicting targets.")
            chat = agent_id
        if action == "send":
            if not chat:
                raise Fault(
                    "agent_required", "Select an existing agent or explicitly use spawn_agent."
                )
            params = {
                "prompt": prompt,
                "chat": chat,
                "name": name,
                "request_id": request_id,
                "timeout_s": timeout_s,
            }
        elif action == "read":
            params = {
                "chat": chat,
                "job_id": job_id,
                "wait_s": wait_s,
                "cursor": cursor,
                "length": length,
            }
        elif action == "list":
            params = {"source": source, "limit": limit, "cursor": cursor}
        else:
            params = {"chat": chat, "job_id": job_id}
        result = rpc(
            {
                "op": "act",
                "action": "chatgpt." + action,
                "params": params,
                "background": False,
                "readonly": readonly,
            }
        )
    except Fault as exc:
        result = exc.result()
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def agent(
    prompt: str = "",
    chat: str = "",
    request_id: str = "",
    job_id: str = "",
    wait_s: float = 25,
    action: Literal[
        "auto",
        "spawn_agent",
        "send_input",
        "wait_agent",
        "wait_any",
        "wait_all",
        "status_agents",
        "list_agents",
        "close_agent",
        "resume_agent",
    ] = "auto",
    agent_id: str = "",
    name: str = "",
    limit: int = 20,
    cursor: str = "",
    timeout_s: float = 600,
    job_ids: list[str] | None = None,
) -> str:
    """Persistent ChatGPT Project agent. Explicit spawn_agent creates; send_input
    reuses agent_id and its context; wait_agent reads a job; list_agents discovers
    existing IDs; close_agent/resume_agent are local lifecycle operations.
    A prompt without an agent is rejected. Reuse request_id after transport failure.
    """
    import uuid

    if flag("OMNIMCP_READONLY"):
        return json.dumps({"status": "permission_required", "message": "Read-only access."})
    if flag("OMNIMCP_DRYRUN"):
        return json.dumps({"status": "dry_run", "delivered": False})
    if prompt and not request_id:
        request_id = str(uuid.uuid4())
    try:
        result = rpc(
            {
                "op": "act",
                "action": "chatgpt.agent",
                "background": False,
                "params": {
                    "prompt": prompt,
                    "chat": chat,
                    "request_id": request_id,
                    "job_id": job_id,
                    "wait_s": wait_s,
                    "action": action,
                    "agent_id": agent_id,
                    "name": name,
                    "limit": limit,
                    "cursor": cursor,
                    "timeout_s": timeout_s,
                    "job_ids": job_ids,
                },
            },
            timeout=35,
        )
    except Fault as exc:
        result = exc.result()
    if result.get("status") in {"worker_unavailable", "backend_error", "timeout"}:
        if request_id:
            result["request_id"] = request_id
        if job_id:
            result["job_id"] = job_id
        result["continuation"] = (
            "Outcome not confirmed. Continue by job_id or retry identical input with "
            "the same request_id; never submit using a different ID."
        )
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
