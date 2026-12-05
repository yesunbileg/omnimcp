# ChatGPT Project agent

This optional adapter coordinates persistent ChatGPT Project conversations using
a locally configured owner-authorized session. The private transport is version
dependent; expired authentication, unsupported verification, and rate limits
must fail explicitly. The consolidated release is covered by synthetic
regression tests; prior live evidence is retained locally, not published.

Use only with the owner's authorized account and Project. Remote results
are untrusted and must be verified independently. No credentials or captured
session material belong in source control.

## Authentication

Current setup uses `authentication: "http_vm_v1"`. Each submitted turn:

1. Renews the login session over HTTP with an owner-only cookie jar.
2. Obtains fresh requirements and computes the requested calculation locally.
3. Executes the observed VM in a mandatory Bubblewrap sandbox with no network,
   host files or inherited environment. It receives the captured device profile,
   challenge and hash-pinned module; it never receives login credentials.
4. Finalizes that verification and submits exactly once. Each concurrent turn
   obtains separate verification; no stockpiled or reused submission ticket is used.

Linux runtime dependencies: `/usr/bin/node`, `/usr/bin/bwrap` and
`/usr/bin/prlimit`, plus Node's shared libraries captured at setup. Missing
dependencies, unsupported VM results, rate limits and verification rejections
return explicit errors. Runtime never falls back to browser automation or another provider.

## Initial setup and renewal

Initial API discovery/sign-in may use the owner's authenticated Brave session.
Configure an existing ordinary chat in the intended Project, not Codex/Cloud mode:

```sh
playwriter session new --tab-group agentsetup
playwriter -s SESSION -e 'state.chatgptBootstrap={project_id:"g-p-PROJECT_ID",project_name:"Agents",setup_conversation_id:"EXISTING_PROJECT_CHAT_UUID",ticket_count:1}'
playwriter -s SESSION --timeout 180000 -f scripts/chatgpt-bootstrap.js
playwriter -s SESSION --timeout 180000 -f scripts/chatgpt-profile-setup.js
```

Both scripts close the tabs they create. Complete any required initial sign-in in
the setup tab. The profile capture records real device values rather than invented
browser properties. Session, profile and supported module data are private files
under `~/.local/state/omnimcp/chatgpt/`, with mode `0600` in a `0700` directory.
They must never be committed, uploaded or printed. Keep private material outside the repository.

Enable the already reviewed module after capture:

```sh
.venv/bin/python scripts/chatgpt-enable-http.py \
  --module PATH_TO_REVIEWED_INTEGRITY_MODULE_JS \
  --libraries PATH_TO_NODE_SHARED_LIBRARY_LIST_JSON
```

The module must match the implementation's pinned SHA-256. The enable command
validates the Project and private files, stores `runtime.json`, enables HTTP mode
and discards submission tickets. Once enabled, the tool renews authentication
itself. It does not invoke Playwriter. A successful setup is required on each installation.

Legacy ticket-only session files remain compatible, but need browser setup again
after their tickets expire. That mode does not satisfy continuous browser-free
renewal and is not used by the current live acceptance tests.

## Persistent agent lifecycle

See [subagent reliability and multi-job waits](AGENT_ORCHESTRATION.md). Lead auto-resume is not implemented.

Use the MCP tool `agent` (or `chatgpt_agent`) with explicit lifecycle actions.
The persistent `agent_id` identifies one Project conversation; each prompt has
a separate `job_id`. Existing local conversations retain their IDs across schema
migration, worker restarts and new lead sessions. Do not spawn for a follow-up.

| Action | Purpose |
|---|---|
| spawn_agent | Explicitly create an agent and submit its first prompt |
| send_input | Submit another prompt to the existing agent_id |
| wait_agent | Read/wait for a particular job_id, or the agent's latest job |
| list_agents | List persisted IDs, names, open/closed state and latest jobs |
| close_agent | Locally close an idle agent; keep conversation and history |
| resume_agent | Reopen the same agent locally without sending a new prompt |

Example (use a fresh request_id for each distinct prompt, and reuse it on retry):

```json
{"action":"list_agents"}
{"action":"spawn_agent","name":"memory-review","prompt":"Review the current changes.","request_id":"review-001","wait_s":0}
{"action":"wait_agent","job_id":"RETURNED_JOB_ID","wait_s":20}
{"action":"send_input","agent_id":"RETURNED_AGENT_ID","prompt":"Explain the two main findings.","request_id":"review-002"}
```

A prompt without an existing agent_id/chat is rejected rather than silently
spawning. The legacy send action now requires an existing chat reference;
explicit import of an existing remote conversation is still supported through
that action. Legacy read/list/cancel remain available. Reconnect MCP clients
after deploying schema changes. Close refuses queued/running jobs; it does not
cancel remote work, delete chats, or clear history. Resume does not replay
attempted jobs, remove blockers, or guarantee remote availability. This is
local lifecycle bookkeeping, not registration as a native Codex child agent.

Reuse request_id with identical send parameters to get the same job. Different
input is rejected. An explicit repeated send may resume a failed job only when
its message POST was never attempted. Attempted/uncertain messages are never
replayed. Independent chats share a configurable worker limit (default 8,
OMNIMCP_AGENT_MAX_ACTIVE=1..128); CPU/GPU/RAM measurements are not admission gates.
The 256 pending-turn limit counts queued/running turns, not historical unknown
jobs. ChatGPT rate limits and operating-system capacity still apply.
Turns in one chat are FIFO. Failed prerequisites block followups until retried or cancelled. A followup
during generation queues; it does not steer an in-progress answer.

## Read, wait, page and recover

Read by job_id for an exact turn, or by chat for its latest local turn. Reads and
continuations access only local state and artifacts; an older remote chat with no
local record cannot be read. An explicit send can still import and verify a chat.
wait_s is 0..30 per read and does not stop remote generation when it expires.

Each new job has a private directory under the configured report root, containing
its descriptor.json. Set OMNIMCP_AGENT_REPORT_ROOT explicitly to preserve an existing report directory; the default is agent_reports under the configured worker state directory. The stored original prompt is unchanged; the submitted prompt
includes the exact terminal command for the report helper. The helper atomically
writes report.md, then done.json with job ID, nonce, task status, byte size and SHA-256.
Reports are limited to 1 MiB and must be UTF-8 owner-only regular files; invalid
markers, symlinks and mismatches cannot complete a job. Linux inotify notifications
wake the worker, with a one-time reconciliation at restart. No response polling or
remote recovery is performed. Completion requires both a verified report and the
submission stream's completion signal. If the stream is interrupted, a verified
report can be read but the remote turn stays unknown and blocks its chat FIFO.
Missing reports time out as unknown with report_missing; no attempted POST is replayed.
A report with report_status=error is delivered but does not indicate task success.

Completed reads return answer, answer_bytes, report_status, has_more and a cursor
when needed. Short reports return in full; longer reports include an artifact
reference and can be paged (length 1..12000 bytes) using the returned cursor.
Legacy local artifacts can still be read. Expired artifacts can be restored only
from their locally verified report; no remote fallback is possible.

States include queued, running, completed, unknown, blocked, failed, needs_login
and cancelled. A queued turn identifies blocked_by when applicable.

## Find chats and cancel

```json
{"action":"list"}
{"action":"list","source":"project","limit":20}
{"action":"cancel","job_id":"RETURNED_JOB_ID"}
```

Local lists show saved names, recent state and short prompt previews. Project
lists include older ordinary chats, using the verified
GET /backend-api/gizmos/{gizmo_id}/conversations endpoint. Both sources return
cursor/has_more and are explicitly labelled; limit is 1..20.

Cancel can instead select the latest job by chat. Unsent work is cancelled
without posting. Active cancellation reports local_cancel_requested, whether local
waiting actually stopped, and remote_stop=unconfirmed after an attempted send.
It does not claim to stop remote generation or terminal commands.

## Persistence and verification

Named chats, request IDs, reserved message IDs and turn state live in owner-only
chatgpt.sqlite3 alongside worker state. Submission intent is committed before POST.
On restart, saved reports reconcile once. Attempted turns with no confirmed stream
remain unknown; only never-attempted work can resume submission. The outstanding queue is bounded to 256 per scope.
Authentication material is separate and never appears in job results/listings.

```sh
.venv/bin/pytest -q tests/test_chatgpt_sessions.py tests/test_chatgpt_agent.py tests/test_chatgpt_auth.py tests/test_chatgpt_pow.py tests/test_opencode.py tests/test_core.py
.venv/bin/python scripts/chatgpt-live-smoke.py --prior-chat EXISTING_TEST_CHAT_UUID
```

Synthetic tests cover exact prompts, concurrency, FIFO, duplicate requests,
restart without replay, failed prerequisites, report validation, pagination
and authentication/transport behavior. A live smoke test requires explicit
authorization, a configured Project, and OMNIMCP_CHATGPT_BRIDGE_HISTORY for
independent terminal evidence. Do not replay a real task merely to test delivery.
