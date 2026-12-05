# OmniMCP subagent orchestration — reliability hardening

Status: tested in isolated worktree. Live worker deployment is separate. The persistent `chatgpt_agent` facade is not native Codex child-agent orchestration.

## Leader workflow (five independent agents)

1. Assign distinct names and write scopes; never submit a shell command that contains five long prompts.
2. For each new agent, use `chatgpt_agent(action="spawn_agent", name="...", prompt="...", request_id="stable-unique-id", wait_s=0)`. Preserve the returned `agent_id` and `job_id` in a durable task manifest. For an already-existing agent, use `send_input` and an exact agent ID.
3. Check once with `chatgpt_agent(action="status_agents")` for minimal counts and current blockers. The compact read-only core action is `chatgpt.status_agents`.
4. Wait on up to 20 exact job IDs with `chatgpt_agent(action="wait_any", job_ids=[...], wait_s=20)` or `wait_all`. These are local condition waits, not remote browser polling. Ready results include terminal statuses and queues blocked by earlier unknown work.
5. Read verified local report with `wait_agent(job_id=...)`; inspect the actual files and test logs before accepting an asset. `completed` means delivery confirmed, not task correctness.
6. Never automatically restart an attempted unknown job or assume a cancelled remote job has stopped. Validate remote state independently before starting conflicting work.

## New source behavior

- `OMNIMCP_AGENT_MAX_ACTIVE=8` is the default, configurable from 1 through 128. This limits simultaneous remote chat submissions in the local worker, not total stored agents. It does not enforce memory, CPU, API or file ownership limits. Five distinct chats can run concurrently.
- The 256 pending-turn admission limit counts `queued` and `running` jobs, **not** historical `unknown`, `failed`, `blocked`, or `needs_login` records. These remain persisted; no history deletion is performed. An unknown predecessor can still block later turns in the same chat.
- `status_agents` returns state counts, compact queued/running job summaries, active limit and whether more are available. It omits prompts. A list of already-stuck agents may require ordinary `list_agents` pagination.
- `wait_any` and `wait_all` accept 1..20 distinct exact job IDs, wait 0..30 seconds and cannot trigger submissions. Cross-Project IDs are rejected. Their results report `blocked_by`, `report_received`, `stream_confirmed`, `delivery_status` and `task_status`.
- `task_status=reported_ok_unverified` means the agent self-reported success, not that its artifact was verified. `reported_error` means the report declares an error. `completed` can coexist with `reported_error`.
- For read-only direct core action access, `chatgpt.status_agents`, `chatgpt.wait_any` and `chatgpt.wait_all` are registered as read-only.

## Explicit limitations

- `wait_any` / `wait_all` let an **active** lead wait for changes. They do **not** restart a terminated Codex model turn. Native Codex lead wake-up requires a separately supported and verified host-side integration; this code does not claim that.
- A job with an attempted remote POST and no confirmed completed stream remains `unknown`. Its local report can be read, but no automatic retry, remote status guess or FIFO-unblocking operation is provided.
- `cancel` cannot guarantee that the remote agent or its terminal commands stopped.
- Different agents may share a filesystem. Apply isolated worktrees, per-agent write directories, manifest checks and an exclusive integration process. This change is **not** an OS sandbox.
- Offsets in `list_agents` are not a stable cross-update snapshot. Always use the returned cursor and do not assume stable pagination while agents change state.
- A transport or GUI integration call can fail separately from the OmniMCP worker. Keep the returned stable request ID when retrying.
- The report SHA-256 checks integrity, not whether a report's claims are true.

## Suggested acceptance

Run isolated unit tests with the **worktree source** in PYTHONPATH:

```bash
PYTHONPATH="$PWD/src" .venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_chatgpt_orchestration.py tests/test_chatgpt_sessions.py \
  tests/test_chatgpt_agent.py tests/test_chatgpt_reports.py \
  tests/test_chatgpt_independent_regressions.py
```

Do not validate production by dispatching duplicate real agent jobs. Never copy a test database over the live user's SQLite state.
