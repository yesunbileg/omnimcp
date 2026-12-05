---
name: omnimcp-agents
description: Coordinate existing OmniMCP ChatGPT Project agents in Codex without duplicate submissions, long shell arguments, or unsupported assumptions about remote status.
compatibility: Codex CLI with the OmniMCP local plugin running on Linux.
---

# Delegate with OmniMCP in Codex

Use the OmniMCP `agent` or `chatgpt_agent` MCP tool directly. Do not wrap multiple full prompts in a `run_command` Bash argument; that tool has a 4096-character per-argument limit.

## Safe control flow

1. If agent IDs are not known, `agent(action="list_agents", limit=20)`; follow the returned `cursor` until `has_more=false`. Never invent cursor offsets or treat `agent_state="open"` as proof that an agent is running.
2. For genuinely new independent tasks, make **separate** `spawn_agent` calls with distinct names, task-specific `prompt` strings, and stable distinct `request_id`. Use `wait_s=0` if you want to continue dispatching. Store returned `agent_id` and `job_id`.
3. To continue an existing agent, use `send_input(agent_id=..., prompt=..., request_id=...)`. Do not spawn again for a follow-up.
4. Read progress with `wait_agent(job_id=..., wait_s=0..30)`; it reads local state and cannot guarantee remote completion while `status=unknown`.
5. Reuse the exact original `request_id` and parameters when handling an uncertain submission; never re-send it with a new ID.
6. Validate reports and changed artifacts independently. `completed` means delivery was confirmed, **not** that all claims were true. If `report_status=error`, the task failed.
7. Before assigning filesystem work, give distinct output directories or worktrees to independent agents. Only the lead should merge assets or changes.

## Limits and unknowns

- Each `list_agents` response has `limit<=20`. Use the server-returned cursor.
- A submitted, interrupted job can remain `unknown` and block later prompts to the same agent. Do not auto-retry or forcibly resolve this.
- `cancel` does not confirm remote execution stopped.
- Inotify/report arrival wakes the OmniMCP worker but does not automatically resume a finished Codex lead turn.
- The plugin requires a compatible installed OmniMCP runtime; query available actions before using new features.
