"""Durable named Project chats, FIFO turns and local report delivery.

One worker owns each Store. Submission intent is committed before the HTTP POST.
Interrupted attempted sends are never replayed; reports arrive only from local files.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid

from omnimcp.adapters import chatgpt as api
from omnimcp.chatgpt_protocol import (
    MAX_PAGE_BYTES,
    MAX_REPLY_BYTES,
    answer_page,
    decode_cursor,
    reply_size,
    scope_for,
    utf8_prefix,
)
from omnimcp.chatgpt_protocol import (
    conversation_id as _conversation_id,
)
from omnimcp.chatgpt_reports import Reports, prompt_for, root_path
from omnimcp.core.execution import Context
from omnimcp.core.registry import Fault

CONTROLLERS = {}
CONTROLLERS_LOCK = threading.RLock()


def _identity():
    session = api.load_session(require_ticket=False)
    return session["project_id"], scope_for(session)


def _remote(ctx, timeout=30):
    deadline = min(ctx.deadline, time.monotonic() + timeout)
    session = api.load_session(require_ticket=False)
    if session.get("authentication") == "http_vm_v1":
        from omnimcp.chatgpt_auth import renew

        session = renew(ctx, api.session_path(), deadline, integrity=False)
    return api.Transport(session, ctx, deadline)


def project_chats(ctx, limit=20, cursor=""):
    transport = _remote(ctx)
    query = {"limit": limit, "owned_only": "true"}
    if cursor:
        query["cursor"] = cursor
    value = transport.read_json(
        "/backend-api/gizmos/"
        + transport.session["project_id"]
        + "/conversations?"
        + urllib.parse.urlencode(query)
    )
    if not isinstance(value.get("items"), list):
        raise Fault("invalid_response", "Project list response is unsupported.")
    items = []
    for item in value["items"]:
        if (
            not isinstance(item, dict)
            or not api._uuid(item.get("id", ""))
            or "codex" in str(item.get("conversation_origin", "")).lower()
        ):
            continue
        items.append(
            {
                "conversation_id": item["id"],
                "title": utf8_prefix(str(item.get("title", "")).encode(), 120),
                "updated_at": item.get("update_time"),
                "url": "https://chatgpt.com/g/"
                + transport.session["project_id"]
                + "/c/"
                + item["id"],
            }
        )
    return {
        "status": "ok",
        "source": "project",
        "items": items,
        "cursor": value.get("cursor"),
        "has_more": bool(value.get("cursor")),
    }


class Progress:
    """Persist transport progress, including intent, before allowing submission."""

    def __init__(self, owner, context, job):
        self.owner, self.context, self.job = owner, context, job
        with owner.condition:
            row = owner._turn(job)
            self.chatgpt_message_id = row["message_id"]
            self.chatgpt_expected_scope = row["scope"]
        self.chatgpt_require_idle = True

    def __getattr__(self, name):
        return getattr(self.context, name)

    def chatgpt_http_request(self, path, method):
        with self.owner.condition:
            row = self.owner._turn(self.job)
            if method == "GET" and row["attempted"]:
                raise Fault("remote_read_forbidden", "Remote answer retrieval is disabled.")
            if method == "GET":
                key = "pre_submission_get"
            elif path == "/backend-api/f/conversation/prepare":
                key = "prepare_post"
            elif path == "/backend-api/f/conversation":
                key = "submission_post"
            else:
                key = "other_post"
            counts = json.loads(row["http_counts"] or "{}")
            counts[key] = counts.get(key, 0) + 1
            self.owner.db.execute(
                "UPDATE turns SET http_counts=? WHERE job_id=?", (json.dumps(counts), self.job)
            )
            self.owner.db.commit()

    def progress(self, value):
        with self.owner.condition:
            self.context.check()
            row = self.owner._turn(self.job)
            if row["cancel_requested"]:
                raise Fault("cancelled", "Local waiting cancelled.")
            cid = value.get("conversation_id") or row["conversation_id"]
            attempted = int(bool(value.get("submitted") or row["attempted"]))
            phase = "waiting" if attempted else value.get("phase", "preparing")
            self.owner.db.execute(
                "UPDATE turns SET attempted=?,conversation_id=?,phase=?,updated=? WHERE job_id=?",
                (attempted, cid, phase, time.time(), self.job),
            )
            if cid:
                self.owner.db.execute(
                    "UPDATE chats SET conversation_id=?,updated=? WHERE id=?",
                    (cid, time.time(), row["chat_id"]),
                )
            self.owner.db.commit()
            if attempted and not row["attempted"]:
                self.owner._collect_report(self.job)
            self.owner.condition.notify_all()
        self.context.progress(value)


class Sessions:
    def __init__(self, store):
        self.store = store
        self.condition = threading.Condition(threading.RLock())
        # Bound concurrent remote chats, not lifetime agent count or the durable queue.
        # Five independent agents still run concurrently by default.
        raw_limit = os.environ.get("OMNIMCP_AGENT_MAX_ACTIVE", "8")
        try:
            self.max_active = int(raw_limit)
        except ValueError:
            raise Fault("invalid_params", "OMNIMCP_AGENT_MAX_ACTIVE must be 1..128.") from None
        if not 1 <= self.max_active <= 128:
            raise Fault("invalid_params", "OMNIMCP_AGENT_MAX_ACTIVE must be 1..128.")
        path = store.root / "chatgpt.sqlite3"
        if path.is_symlink():
            raise Fault("permission_required", "Session database cannot be a symlink.")
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Fault("permission_required", "Session database must be owner-only.")
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS chats(
              id TEXT PRIMARY KEY,scope TEXT NOT NULL,name TEXT,conversation_id TEXT,
              created REAL NOT NULL,updated REAL NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS chat_names ON chats(scope,name)
              WHERE name IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS chat_remote ON chats(scope,conversation_id)
              WHERE conversation_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS turns(
              seq INTEGER PRIMARY KEY AUTOINCREMENT,job_id TEXT UNIQUE NOT NULL,
              scope TEXT NOT NULL,chat_id TEXT NOT NULL,request_id TEXT NOT NULL,
              fingerprint TEXT NOT NULL,prompt TEXT NOT NULL,timeout REAL NOT NULL,
              message_id TEXT NOT NULL,conversation_id TEXT,state TEXT NOT NULL,
              phase TEXT NOT NULL,attempted INTEGER NOT NULL DEFAULT 0,
              cancel_requested INTEGER NOT NULL DEFAULT 0,kind TEXT NOT NULL DEFAULT 'send',
              result TEXT,created REAL NOT NULL,updated REAL NOT NULL,
              UNIQUE(scope,request_id));
        """)
        if "closed_at" not in {r["name"] for r in self.db.execute("PRAGMA table_info(chats)")}:
            self.db.execute("ALTER TABLE chats ADD COLUMN closed_at REAL")
        for column, definition in [
            ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ("next_attempt", "REAL NOT NULL DEFAULT 0"),
            ("report_mode", "INTEGER NOT NULL DEFAULT 0"),
            ("stream_done", "INTEGER NOT NULL DEFAULT 0"),
            ("report_result", "TEXT"),
            ("report_deadline", "REAL NOT NULL DEFAULT 0"),
            ("http_counts", "TEXT"),
        ]:
            if column not in {r["name"] for r in self.db.execute("PRAGMA table_info(turns)")}:
                self.db.execute(f"ALTER TABLE turns ADD COLUMN {column} {definition}")
        self.threads = set()
        self.contexts = {}
        self.active_chats = set()
        self.closed = False
        # Intent survives process death. Only never-attempted sends can resume.
        interrupted = self.db.execute("SELECT * FROM turns WHERE state='running'").fetchall()
        self.db.execute(
            """UPDATE turns SET state=CASE WHEN cancel_requested THEN 'cancelled'
                           WHEN attempted AND stream_done AND report_deadline>? THEN 'running'
                           WHEN attempted THEN 'unknown' ELSE 'queued' END,
                           phase=CASE WHEN attempted AND stream_done AND report_deadline>?
                                AND NOT cancel_requested THEN 'restart_waiting_report'
                                ELSE 'worker_restarted' END WHERE state='running'""",
            (time.time(), time.time()),
        )
        self.db.execute(
            "UPDATE turns SET state='cancelled',phase='cancelled' "
            "WHERE cancel_requested=1 AND state != 'completed'"
        )
        self.db.commit()
        for previous in interrupted:
            row = self._turn(previous["job_id"])
            if row["state"] != "running":
                status = {"queued": "queued", "unknown": "failed", "cancelled": "cancelled"}[
                    row["state"]
                ]
                self.store.update_job(row["job_id"], status, {"status": row["phase"]})
        self.reports = Reports(root_path(), self._report_event)
        # Reconcile once at startup. Never re-submit an attempted turn.
        with self.condition:
            for row in self.db.execute(
                "SELECT * FROM turns WHERE report_mode=1 AND state != 'cancelled'"
            ).fetchall():
                try:
                    self.reports.register(
                        row["job_id"], row["message_id"], watch=not bool(row["report_result"])
                    )
                    self._collect_report(row["job_id"], pump=False)
                except (OSError, ValueError):
                    pass
        self.scheduler = threading.Thread(
            target=self._schedule, name="chatgpt-scheduler", daemon=True
        )
        self.scheduler.start()

    def _schedule(self):
        # Only local deadlines and explicit queue changes wake this scheduler.
        # Report files are observed exclusively by inotify and startup reconciliation.
        with self.condition:
            while not self.closed:
                try:
                    now = time.time()
                    for row in self.db.execute(
                        """SELECT * FROM turns WHERE report_mode=1 AND report_result IS NULL
                           AND attempted=1 AND report_deadline>0 AND report_deadline<=?
                           AND (phase='restart_waiting_report' OR phase='worker_restarted')
                           AND state IN ('running','unknown')""",
                        (now,),
                    ).fetchall():
                        self._finish(
                            row,
                            {
                                "status": "report_missing",
                                "submitted": True,
                                "stream_done": bool(row["stream_done"]),
                            },
                        )
                    self._pump()
                    # Retry only due never-attempted submissions, not unknown outcomes.
                    due = self.db.execute(
                        """SELECT MIN(next_attempt) FROM turns WHERE state='queued'
                           AND next_attempt>?""",
                        (now,),
                    ).fetchone()[0]
                    report_due = self.db.execute(
                        """SELECT MIN(report_deadline) FROM turns WHERE report_mode=1
                           AND report_result IS NULL AND attempted=1 AND report_deadline>?
                           AND (phase='restart_waiting_report' OR phase='worker_restarted')
                           AND state IN ('running','unknown')""",
                        (now,),
                    ).fetchone()[0]
                    deadlines = [d for d in (due, report_due) if d is not None]
                    self.condition.notify_all()
                    self.condition.wait(max(0, min(deadlines) - time.time()) if deadlines else None)
                except Exception:
                    # No filesystem/network polling on failure; a new operation can retry.
                    self.condition.wait()

    def _turn(self, job):
        row = self.db.execute("SELECT * FROM turns WHERE job_id=?", (job,)).fetchone()
        if row is None:
            raise Fault("not_found", "Unknown ChatGPT job.")
        return row

    def _chat(self, scope, reference):
        row = self.db.execute(
            "SELECT * FROM chats WHERE scope=? AND (id=? OR name=? OR conversation_id=?)",
            (scope, reference, reference, reference),
        ).fetchone()
        if row is None:
            raise Fault("not_found", "Unknown chat; use list or provide its ID/link.")
        return row

    def _import_chat(self, ctx, project, scope, reference):
        """Verify an unregistered remote reference without holding the queue lock."""
        cid = _conversation_id(reference, project) if reference else ""
        if not cid:
            return
        with self.condition:
            try:
                self._chat(scope, cid)
                return
            except Fault:
                pass
        transport = _remote(ctx)
        if hasattr(transport, "session") and scope_for(transport.session) != scope:
            raise Fault("project_changed", "Configured Project/account changed during import.")
        api._conversation(transport, cid)
        with self.condition:
            now = time.time()
            self.db.execute(
                "INSERT OR IGNORE INTO chats(id,scope,name,conversation_id,created,updated) "
                "VALUES(?,?,?,?,?,?)",
                ("c_" + uuid.uuid4().hex[:16], scope, None, cid, now, now),
            )
            self.db.commit()

    def _resolve(self, ctx, project, scope, reference, name="", *, create=False):
        cid = _conversation_id(reference, project) if reference else ""
        lookup = cid or reference
        if lookup:
            row = self._chat(scope, lookup)
        elif create:
            now = time.time()
            local = "c_" + uuid.uuid4().hex[:16]
            self.db.execute(
                "INSERT INTO chats(id,scope,name,conversation_id,created,updated) "
                "VALUES(?,?,?,?,?,?)",
                (local, scope, None, None, now, now),
            )
            row = self._chat(scope, local)
        else:
            raise Fault("invalid_params", "Specify chat or job_id.")
        if name:
            if not re.fullmatch(r"[\w][\w .:-]{0,79}", name):
                raise Fault("invalid_params", "Chat names must be 1..80 simple characters.")
            existing = self.db.execute(
                "SELECT id FROM chats WHERE scope=? AND name=?", (scope, name)
            ).fetchone()
            if existing and existing["id"] != row["id"]:
                raise Fault("name_conflict", "That chat name already exists; send with chat=name.")
            if row["name"] and row["name"] != name:
                raise Fault("name_conflict", "This chat already has a name.")
            self.db.execute("UPDATE chats SET name=? WHERE id=?", (name, row["id"]))
            row = self._chat(scope, row["id"])
        self.db.commit()
        return row

    def send(self, ctx, prompt, chat="", name="", request_id="", timeout_s=600):
        if (
            not isinstance(prompt, str)
            or not prompt.strip()
            or "\0" in prompt
            or len(prompt.encode()) > 64000
            or not math.isfinite(timeout_s)
            or not 1 <= timeout_s <= 3600
            or (request_id and not re.fullmatch(r"[\w.:-]{1,128}", request_id))
        ):
            raise Fault("invalid_params", "Provide a prompt and a valid request ID/timeout.")
        if name and (
            not re.fullmatch(r"[\w][\w .:-]{0,79}", name)
            or api._uuid(name)
            or name.startswith("c_")
        ):
            raise Fault("invalid_params", "Choose a simple non-ID chat name.")
        project, scope = _identity()
        request_id = request_id or str(uuid.uuid4())
        fingerprint = hashlib.sha256(
            json.dumps([prompt, chat, name, timeout_s], ensure_ascii=False).encode()
        ).hexdigest()
        # Fast idempotent lookup first; a repeated request needs no remote import.
        with self.condition:
            known = self.db.execute(
                "SELECT 1 FROM turns WHERE scope=? AND request_id=?", (scope, request_id)
            ).fetchone()
        if not known:
            self._import_chat(ctx, project, scope, chat)
        with self.condition:
            if self.closed:
                raise Fault("worker_unavailable", "Session worker is stopping.")
            prior = self.db.execute(
                "SELECT * FROM turns WHERE scope=? AND request_id=?", (scope, request_id)
            ).fetchone()
            if prior:
                if prior["fingerprint"] != fingerprint:
                    raise Fault(
                        "request_conflict", "Request ID was already used with different input."
                    )
                resumed = (
                    prior["state"] in {"failed", "needs_login", "blocked"}
                    and not prior["attempted"]
                )
                if resumed:
                    if self._chat(scope, prior["chat_id"])["closed_at"] is not None:
                        raise Fault(
                            "agent_closed", "Resume the agent before retrying an unsent job."
                        )
                    self.db.execute(
                        "UPDATE turns SET state='queued',phase='queued',result=NULL, "
                        "retry_count=0,next_attempt=0 WHERE job_id=?",
                        (prior["job_id"],),
                    )
                    self.db.commit()
                    self._pump()
                    self.condition.notify_all()
                return {
                    **self._summary(self._turn(prior["job_id"])),
                    "reused": True,
                    **({"resumed": True} if resumed else {}),
                }
            if (
                self.db.execute(
                    "SELECT COUNT(*) FROM turns WHERE scope=? AND state IN ('queued','running')",
                    (scope,),
                ).fetchone()[0]
                >= 256
            ):
                raise Fault("queue_full", "This Project already has 256 queued/running turns.")
            if name:
                existing = self.db.execute(
                    "SELECT id FROM chats WHERE scope=? AND name=?", (scope, name)
                ).fetchone()
                if existing and not chat:
                    raise Fault("name_conflict", "That name already exists; use chat=name.")
            row = self._resolve(ctx, project, scope, chat, name, create=not chat)
            if row["closed_at"] is not None:
                raise Fault(
                    "agent_closed", "Use resume_agent before sending input.", agent_id=row["id"]
                )
            job = self.store.create_job("chatgpt.send")
            now = time.time()
            message_id = str(uuid.uuid4())
            try:
                self.reports.register(job, message_id, create=True)
            except (OSError, ValueError) as exc:
                self.store.update_job(job, "failed", {"status": "report_directory_invalid"})
                raise Fault(
                    "report_directory_invalid", "Cannot create private local report directory."
                ) from exc
            self.db.execute(
                """INSERT INTO turns(job_id,scope,chat_id,request_id,fingerprint,
              prompt,timeout,message_id,conversation_id,state,phase,created,updated,report_mode)
              VALUES(?,?,?,?,?,?,?,?,?,'queued','queued',?,?,1)""",
                (
                    job,
                    scope,
                    row["id"],
                    request_id,
                    fingerprint,
                    prompt,
                    timeout_s,
                    message_id,
                    row["conversation_id"],
                    now,
                    now,
                ),
            )
            self.db.execute("UPDATE chats SET updated=? WHERE id=?", (now, row["id"]))
            self.db.commit()
            self._pump()
            self.condition.notify_all()
            return self._summary(self._turn(job))

    def _agent_info(self, chat):
        return {
            "agent_id": chat["id"],
            "chat": chat["name"] or chat["id"],
            "conversation_id": chat["conversation_id"],
            "agent_state": "closed" if chat["closed_at"] is not None else "open",
        }

    def _agent_target(self, scope, agent_id="", chat=""):
        # Local identity only: selecting an agent never imports or creates a chat.
        if agent_id and not re.fullmatch(r"c_[0-9a-f]{16}", agent_id):
            raise Fault("invalid_params", "Use an agent_id from spawn_agent or list_agents.")
        if not (agent_id or chat):
            raise Fault("agent_required", "Select an existing agent or explicitly spawn_agent.")
        row = self._chat(scope, agent_id or chat)
        if agent_id and chat and self._chat(scope, chat)["id"] != row["id"]:
            raise Fault("invalid_params", "agent_id and chat refer to different agents.")
        return row

    def _set_agent_closed(self, scope, agent_id, chat, closed):
        with self.condition:
            row = self._agent_target(scope, agent_id, chat)
            if closed:
                pending = self.db.execute(
                    "SELECT job_id FROM turns WHERE chat_id=? "
                    "AND state IN ('queued','running') ORDER BY seq LIMIT 1",
                    (row["id"],),
                ).fetchone()
                if pending or row["id"] in self.active_chats:
                    raise Fault(
                        "agent_busy",
                        "Wait for or cancel pending jobs before closing.",
                        agent_id=row["id"],
                        **({"job_id": pending["job_id"]} if pending else {}),
                    )
            if (row["closed_at"] is not None) != closed:
                now = time.time()
                self.db.execute(
                    "UPDATE chats SET closed_at=?,updated=? WHERE id=?",
                    (now if closed else None, now, row["id"]),
                )
                self.db.commit()
            return {
                "status": "ok",
                **self._agent_info(self._chat(scope, row["id"])),
                "remote_stop": "not_requested",
                "lifecycle": "local_only",
            }

    def agent(
        self,
        ctx,
        prompt="",
        chat="",
        request_id="",
        job_id="",
        wait_s=25,
        action="auto",
        agent_id="",
        name="",
        limit=20,
        cursor="",
        timeout_s=600,
        job_ids=None,
    ):
        """Persistent agent lifecycle. Only an explicit spawn creates a chat."""
        if not math.isfinite(wait_s) or not 0 <= wait_s <= 30:
            raise Fault("invalid_params", "wait_s must be 0..30 seconds.")
        if action == "auto":
            action = "send_input" if prompt else "wait_agent"
        if action not in {
            "spawn_agent",
            "send_input",
            "wait_agent",
            "wait_any",
            "wait_all",
            "status_agents",
            "resume_agent",
            "close_agent",
            "list_agents",
        }:
            raise Fault(
                "invalid_params",
                "Use spawn_agent, send_input, wait_agent, resume_agent, "
                "close_agent or list_agents.",
            )
        if action == "status_agents":
            if prompt or agent_id or chat or job_id or request_id or name or cursor or job_ids:
                raise Fault("invalid_params", "status_agents accepts only limit.")
            return self.status_agents(limit=limit)
        if action in {"wait_any", "wait_all"}:
            if prompt or agent_id or chat or job_id or request_id or name or cursor or limit != 20:
                raise Fault("invalid_params", "wait_any/wait_all accept job_ids and wait_s only.")
            return self.wait_many(ctx, job_ids, wait_s=wait_s, all_done=action == "wait_all")
        if job_ids is not None:
            raise Fault("invalid_params", "job_ids is only valid for wait_any/wait_all.")
        if action == "list_agents":
            if prompt or agent_id or chat or job_id or request_id or name:
                raise Fault("invalid_params", "list_agents takes only pagination parameters.")
            return self.list(ctx, source="local", limit=limit, cursor=cursor)
        if cursor or limit != 20:
            raise Fault("invalid_params", "Pagination is only supported by list_agents.")
        _, scope = _identity()
        if action in {"close_agent", "resume_agent"}:
            if prompt or job_id or request_id or name:
                raise Fault(
                    "invalid_params", "Close/resume by agent ID; send prompts with send_input."
                )
            return self._set_agent_closed(scope, agent_id, chat, action == "close_agent")
        deadline = min(ctx.deadline, time.monotonic() + max(1, wait_s))
        local = Context(ctx.store, cancelled=ctx.cancelled, deadline=deadline)
        if action in {"spawn_agent", "send_input"}:
            if not prompt or job_id:
                raise Fault("invalid_params", "Provide prompt without job_id.")
            if action == "spawn_agent":
                if agent_id or chat:
                    raise Fault("invalid_params", "Use send_input for existing agents.")
                target = ""
            else:
                if name:
                    raise Fault("invalid_params", "name is only supported by spawn_agent.")
                with self.condition:
                    target = self._agent_target(scope, agent_id, chat)["id"]
            request_id = request_id or str(uuid.uuid4())
            try:
                queued = self.send(
                    local,
                    prompt,
                    chat=target,
                    name=name,
                    request_id=request_id,
                    timeout_s=timeout_s,
                )
            except Fault as exc:
                return {**exc.result(), "request_id": request_id}
            job_id, chat = queued["job_id"], queued["agent_id"]
        else:
            if prompt or name or (job_id and request_id):
                raise Fault(
                    "invalid_params",
                    "wait_agent takes a job_id, request_id or existing agent_id without a prompt.",
                )
            with self.condition:
                chat = self._agent_target(scope, agent_id, chat)["id"] if agent_id or chat else ""
                if request_id:
                    row = self.db.execute(
                        "SELECT job_id FROM turns WHERE scope=? AND request_id=?",
                        (scope, request_id),
                    ).fetchone()
                    if not row:
                        raise Fault("not_found", "No persisted operation for this request_id.")
                    job_id = row["job_id"]
                if not job_id and not chat:
                    raise Fault("agent_required", "Use list_agents or select an agent/job.")
        value = self.read(
            local, chat=chat, job_id=job_id, wait_s=min(wait_s, max(0, deadline - time.monotonic()))
        )
        if "answer" in value and value.get("has_more"):
            value["answer_preview"] = utf8_prefix(value.pop("answer").encode(), 2048)
            value.pop("cursor", None)
            value["answer_delivery"] = "artifact"
            value["answer_access"] = "Read answer_path or fetch answer_artifact."
        if value["status"] != "completed":
            value["continuation"] = (
                "Use wait_agent(job_id=...) for this job; do not resend an attempted prompt."
            )
        return value

    def _summary(self, row):
        chat = self._chat(row["scope"], row["chat_id"])
        result = json.loads(row["result"]) if row["result"] else {}
        blocker = self.db.execute(
            "SELECT job_id,state FROM turns WHERE chat_id=? AND seq<? "
            "AND (state IN ('unknown','blocked','failed','needs_login') "
            "OR (state='cancelled' AND attempted=1 AND stream_done=0)) "
            "ORDER BY seq LIMIT 1",
            (row["chat_id"], row["seq"]),
        ).fetchone()
        return {
            "status": row["state"],
            "phase": row["phase"],
            "job_id": row["job_id"],
            "request_id": row["request_id"],
            # Delivery and reported task outcome are not the same thing.
            "delivery_status": "confirmed"
            if row["state"] == "completed"
            else "unconfirmed"
            if row["attempted"]
            else "not_sent",
            "task_status": "reported_error"
            if (
                json.loads(row["report_result"] or "{}").get("report_status")
                or result.get("report_status")
            )
            == "error"
            else "reported_ok_unverified"
            if (
                json.loads(row["report_result"] or "{}").get("report_status")
                or result.get("report_status")
            )
            == "ok"
            else "unverified",
            "report_received": bool(row["report_result"]),
            "stream_confirmed": bool(row["stream_done"]),
            "safe_to_retry": bool(
                not row["attempted"] and row["state"] in {"failed", "blocked", "needs_login"}
            ),
            **self._agent_info(chat),
            "submitted_message_id": row["message_id"],
            **(
                {"blocked_by": blocker["job_id"], "blocking_status": blocker["state"]}
                if blocker and row["state"] == "queued"
                else {}
            ),
            "http_counts": json.loads(row["http_counts"] or "{}"),
            "remote_state": "finished"
            if row["stream_done"] or row["state"] == "completed"
            else "unknown"
            if row["attempted"]
            else "not_sent",
            "submission": "confirmed"
            if row["state"] == "completed"
            else "unconfirmed"
            if row["attempted"]
            else "not_sent",
            **({"error": result["status"]} if result.get("status") not in {None, "ok"} else {}),
            **(
                {
                    "local_wait_stopped": row["state"] != "running",
                    "local_cancel_requested": True,
                    "remote_stop": "unconfirmed",
                }
                if row["cancel_requested"] and row["attempted"]
                else {}
            ),
        }

    def _pump(self):
        if self.closed:
            return
        # Only the oldest outstanding turn of a chat can run. Unknown outcomes block it.
        try:
            _, scope = _identity()
        except Fault:
            return
        rows = self.db.execute(
            """
          SELECT t.* FROM turns t
          WHERE t.scope=? AND t.state='queued' AND t.next_attempt<=?
            AND NOT EXISTS(
            SELECT 1 FROM turns older WHERE older.chat_id=t.chat_id AND older.seq<t.seq
            AND (older.state IN ('queued','running','unknown','blocked','failed','needs_login')
              OR (older.state='cancelled' AND older.attempted=1 AND older.stream_done=0)))
          ORDER BY t.seq""",
            (scope, time.time()),
        ).fetchall()
        for row in rows:
            if len(self.active_chats) >= self.max_active:
                break
            if row["chat_id"] in self.active_chats:
                continue
            if row["cancel_requested"]:
                continue
            # Legacy never-attempted queued work adopts local reports.
            try:
                self.reports.register(
                    row["job_id"], row["message_id"], create=not row["report_mode"]
                )
            except (OSError, ValueError):
                self._finish(row, {"status": "report_directory_invalid", "submitted": False})
                continue
            if not row["report_mode"]:
                self.db.execute("UPDATE turns SET report_mode=1 WHERE job_id=?", (row["job_id"],))
                self.db.commit()
            context = Context(self.store, job_id=row["job_id"])
            self.contexts[row["job_id"]] = context
            self.active_chats.add(row["chat_id"])
            self.db.execute(
                "UPDATE turns SET state='running',phase='preparing',updated=?, "
                "report_deadline=? WHERE job_id=?",
                (time.time(), time.time() + row["timeout"], row["job_id"]),
            )
            self.db.commit()
            self.store.update_job(row["job_id"], "running")
            thread = threading.Thread(
                target=self._deliver,
                args=(row["job_id"], context),
                name="chatgpt-turn",
                daemon=True,
            )
            self.threads.add(thread)
            thread.start()

    def _report_event(self, job):
        with self.condition:
            if not self.closed:
                with contextlib.suppress(Fault, OSError, ValueError):
                    self._collect_report(job)
                self.condition.notify_all()

    def _collect_report(self, job, pump=True):
        row = self._turn(job)
        if row["cancel_requested"] or not row["report_mode"] or not row["attempted"]:
            return
        if not row["report_result"]:
            found = self.reports.read(job, row["message_id"])
            if found is None:
                return
            marker, raw = found
            result = {
                "answer_artifact": api._store_answer(Context(self.store, job_id=job), raw),
                "answer_bytes": len(raw),
                "report_status": marker["status"],
                "report_sha256": marker["sha256"],
                "report_path": str(self.reports.path / job / "report.md"),
            }
            self.db.execute(
                "UPDATE turns SET report_result=? WHERE job_id=?", (json.dumps(result), job)
            )
            self.db.commit()
        self.reports.settle(job)
        if row["stream_done"] and (
            row["state"] == "unknown" or row["phase"] == "restart_waiting_report"
        ):
            self._finish(self._turn(job), {"status": "ok", "submitted": True, "stream_done": True})
            if pump:
                self._pump()

    def _deliver(self, job, context):
        try:
            with self.condition:
                row = dict(self._turn(job))
                cid = self._chat(row["scope"], row["chat_id"])["conversation_id"] or ""
                if row["cancel_requested"]:
                    context.cancelled.set()
            proxy = Progress(self, context, job)
            context.deadline = time.monotonic() + row["timeout"]
            result = api.run(
                proxy,
                prompt_for(row["prompt"], self.reports.path, job),
                cid,
                timeout_s=row["timeout"],
            )
            with self.condition:
                current = self._turn(job)
                if result.get("stream_done") is True and result.get("status") == "ok":
                    self.db.execute(
                        "UPDATE turns SET stream_done=1,phase='waiting_report' WHERE job_id=?",
                        (job,),
                    )
                    self.db.commit()
                if current["attempted"]:
                    self._collect_report(job)
                    self.condition.notify_all()
                    while (
                        not self._turn(job)["report_result"]
                        and not self._turn(job)["cancel_requested"]
                        and not self.closed
                    ):
                        remaining = context.deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self.condition.wait(remaining)
                    if not self._turn(job)["report_result"] and not self.closed:
                        result = {
                            **result,
                            "stream_error": result.get("status"),
                            "status": "report_missing",
                        }
        except Fault as exc:
            result = exc.result()
        except Exception:
            result = {"status": "backend_error", "message": "ChatGPT turn failed locally."}
        with self.condition:
            row = self._turn(job)
            if self.closed and not row["attempted"] and not row["cancel_requested"]:
                self.db.execute(
                    "UPDATE turns SET state='queued',phase='worker_restarted' WHERE job_id=?",
                    (job,),
                )
                self.db.commit()
            else:
                if (
                    self.closed
                    and row["attempted"]
                    and not row["cancel_requested"]
                    and not (row["stream_done"] and row["report_result"])
                ):
                    result = {**result, "status": "worker_restarted"}
                self._finish(row, result)
            self.threads.discard(threading.current_thread())
            self.contexts.pop(job, None)
            self.active_chats.discard(row["chat_id"])
            self._pump()
            self.condition.notify_all()

    def _finish(self, row, result):
        code = result.get("status", "invalid_response")
        if row["attempted"] and code == "timeout" and not row["report_result"]:
            code = "report_missing"
            result = {**result, "status": code}
        if result.get("submitted") and not row["attempted"]:
            self.db.execute("UPDATE turns SET attempted=1 WHERE job_id=?", (row["job_id"],))
            self.db.commit()
            row = self._turn(row["job_id"])
        if (
            not row["attempted"]
            and not row["cancel_requested"]
            and not self.closed
            and code in {"network_error", "timeout", "rate_limited"}
            and row["retry_count"] < 3
        ):
            delay = 2 ** row["retry_count"]
            self.db.execute(
                "UPDATE turns SET state='queued',phase='retry_backoff',retry_count=retry_count+1,"
                "next_attempt=?,result=?,updated=? WHERE job_id=?",
                (time.time() + delay, json.dumps(result), time.time(), row["job_id"]),
            )
            self.db.commit()
            return
        if row["cancel_requested"] or code == "cancelled":
            state = "cancelled"
        elif code == "ok" and row["stream_done"] and row["report_result"]:
            state = "completed"
        elif code == "ok":
            state = "unknown"
            result = {**result, "status": "report_missing"}
        elif code == "conversation_busy" and not row["attempted"]:
            state = "blocked"
        elif row["attempted"]:
            state = "unknown"
        else:
            state = "needs_login" if code == "authentication_required" else "failed"
        if row["report_result"] and not row["cancel_requested"]:
            result = {**result, **json.loads(row["report_result"])}
        cid = result.get("conversation_id") or row["conversation_id"]
        if cid:
            self.db.execute(
                "UPDATE chats SET conversation_id=?,updated=? WHERE id=?",
                (cid, time.time(), row["chat_id"]),
            )
        self.db.execute(
            "UPDATE turns SET state=?,phase=?,result=?,conversation_id=?, "
            "updated=?,next_attempt=? WHERE job_id=?",
            (
                state,
                state,
                json.dumps(result, ensure_ascii=False),
                cid,
                time.time(),
                0,
                row["job_id"],
            ),
        )
        self.db.commit()
        if state == "cancelled":
            self.reports.settle(row["job_id"])
        self.store.update_job(
            row["job_id"],
            "succeeded"
            if state == "completed" and result.get("report_status") != "error"
            else "cancelled"
            if state == "cancelled"
            else "failed",
            result,
        )

    def _select(self, ctx, project, scope, chat, job):
        # Read/cancel never import a remote chat or renew authentication.
        with self.condition:
            if job:
                row = self._turn(job)
                if row["scope"] != scope:
                    raise Fault("not_found", "Job does not belong to this Project/account.")
                if chat and self._resolve(ctx, project, scope, chat)["id"] != row["chat_id"]:
                    raise Fault("invalid_params", "Chat and job_id refer to different work.")
                return row
            target = self._resolve(ctx, project, scope, chat)
            row = self.db.execute(
                "SELECT * FROM turns WHERE chat_id=? ORDER BY seq DESC LIMIT 1", (target["id"],)
            ).fetchone()
            if row:
                return row
        raise Fault("not_found", "No local report or saved answer for this chat.")

    def read(self, ctx, chat="", job_id="", wait_s=0, cursor="", length=12000):
        if (
            not math.isfinite(wait_s)
            or not 0 <= wait_s <= 30
            or type(length) is not int
            or not 1 <= length <= MAX_PAGE_BYTES
        ):
            raise Fault("invalid_params", "wait_s must be 0..30 and length 1..12000 bytes.")
        project, scope = _identity()
        job_id, position, stamp = decode_cursor(cursor, job_id)
        selected = self._select(ctx, project, scope, chat, job_id)
        with self.condition:
            deadline = min(ctx.deadline, time.monotonic() + wait_s)
            while True:
                row = self._turn(selected["job_id"])
                result = self._summary(row)
                if (
                    row["state"] not in {"queued", "running"}
                    or result.get("blocked_by")
                    or row["cancel_requested"]
                    or time.monotonic() >= deadline
                ):
                    break
                ctx.check()
                self.condition.wait(min(0.25, max(0, deadline - time.monotonic())))
            if row["cancel_requested"]:
                return result
            saved = json.loads(row["report_result"] or row["result"] or "{}")
            if not saved.get("answer_artifact"):
                return result
            try:
                path = self.store.path(saved["answer_artifact"])
                raw = path.read_bytes()
                if len(raw) > 1024 * 1024:
                    raise ValueError("Oversized artifact")
                if (
                    saved.get("report_sha256")
                    and hashlib.sha256(raw).hexdigest() != saved["report_sha256"]
                ):
                    raise ValueError("Invalid artifact hash")
            except (Fault, KeyError, OSError, ValueError):
                # Local validated report can replace an expired local artifact; no remote access.
                found = (
                    self.reports.read(row["job_id"], row["message_id"])
                    if row["report_mode"]
                    else None
                )
                if not found or found[0]["sha256"] != saved.get("report_sha256"):
                    return {
                        **result,
                        "status": "unknown",
                        "phase": "answer_unavailable",
                        "error": "answer_unavailable",
                        "answer_available": False,
                    }
                marker, raw = found
                path = self.reports.path / row["job_id"] / "report.md"
                saved["answer_artifact"] = api._store_answer(
                    Context(self.store, job_id=row["job_id"]), raw
                )
                self.db.execute(
                    "UPDATE turns SET report_result=? WHERE job_id=?",
                    (json.dumps(saved), row["job_id"]),
                )
                self.db.commit()
                path = self.store.path(saved["answer_artifact"])
            result.update(
                {
                    key: saved[key]
                    for key in ("answer_artifact", "report_status", "report_sha256", "report_path")
                    if key in saved
                }
            )
            result["answer_path"] = str(path)
            return answer_page(result, raw, position, stamp, length)

    def wait_many(self, ctx, job_ids, wait_s=0, all_done=False):
        """Read-only, local-only multi-job wait; no prompt submission or remote polling."""
        if (
            not isinstance(job_ids, list)
            or not 1 <= len(job_ids) <= 20
            or any(
                not isinstance(job, str) or not re.fullmatch(r"j[0-9a-f]{16}", job)
                for job in job_ids
            )
            or len(set(job_ids)) != len(job_ids)
            or not math.isfinite(wait_s)
            or not 0 <= wait_s <= 30
        ):
            raise Fault("invalid_params", "Provide 1..20 distinct job IDs and wait_s=0..30.")
        _, scope = _identity()
        with self.condition:
            # Validate every job before returning any data (cross-scope is not_found).
            for job in job_ids:
                if self._turn(job)["scope"] != scope:
                    raise Fault("not_found", "Job does not belong to this Project/account.")
            deadline = min(ctx.deadline, time.monotonic() + wait_s)
            while True:
                summaries = [self._summary(self._turn(job)) for job in job_ids]
                attention = [
                    item
                    for item in summaries
                    if item["status"] not in {"queued", "running"} or item.get("blocked_by")
                ]
                if len(attention) == len(summaries) if all_done else bool(attention):
                    break
                if time.monotonic() >= deadline:
                    break
                ctx.check()
                self.condition.wait(min(0.25, deadline - time.monotonic()))
            # Keep the result small: never return prompt previews or report content.
            selected = summaries if all_done else attention
            fields = (
                "job_id",
                "agent_id",
                "status",
                "phase",
                "task_status",
                "delivery_status",
                "report_received",
                "stream_confirmed",
                "blocked_by",
                "blocking_status",
                "remote_state",
            )
            return {
                "status": "ok",
                "mode": "all" if all_done else "any",
                "items": [{k: item[k] for k in fields if k in item} for item in selected],
                "ready_count": len(attention),
                "pending_count": len(summaries) - len(attention),
                "all_settled_or_blocked": len(attention) == len(summaries),
            }

    def status_agents(self, limit=20):
        """Bounded local status dashboard; does not list prompts or call remote APIs."""
        if type(limit) is not int or not 1 <= limit <= 20:
            raise Fault("invalid_params", "limit must be 1..20.")
        _, scope = _identity()
        with self.condition:
            counts = dict(
                self.db.execute(
                    "SELECT state, COUNT(*) FROM turns WHERE scope=? GROUP BY state",
                    (scope,),
                ).fetchall()
            )
            rows = self.db.execute(
                "SELECT * FROM turns WHERE scope=? AND state IN ('running','queued') "
                "ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END,seq LIMIT ?",
                (scope, limit + 1),
            ).fetchall()
            active = [self._summary(row) for row in rows[:limit]]
            fields = (
                "job_id",
                "agent_id",
                "status",
                "phase",
                "blocked_by",
                "blocking_status",
                "report_received",
                "remote_state",
            )
            return {
                "status": "ok",
                "counts": counts,
                "active_limit": self.max_active,
                "running_now": len(self.active_chats),
                "items": [{k: item[k] for k in fields if k in item} for item in active],
                "has_more": len(rows) > limit,
                "unknown_needs_reconciliation": counts.get("unknown", 0),
                "remote_completion_not_inferred": True,
            }

    def list(self, ctx, source="local", limit=20, cursor=""):
        if type(limit) is not int or not 1 <= limit <= 20:
            raise Fault("invalid_params", "limit must be 1..20.")
        if source == "project":
            return project_chats(ctx, limit, cursor)
        if source != "local":
            raise Fault("invalid_params", "source must be local or project.")
        project, scope = _identity()
        try:
            offset = int(cursor or 0)
            if offset < 0:
                raise ValueError
        except ValueError:
            raise Fault("invalid_params", "Invalid list cursor.") from None
        with self.condition:
            chats = self.db.execute(
                "SELECT * FROM chats WHERE scope=? ORDER BY updated DESC,id LIMIT ? OFFSET ?",
                (scope, limit + 1, offset),
            ).fetchall()
            items = []
            for chat in chats[:limit]:
                row = self.db.execute(
                    "SELECT * FROM turns WHERE chat_id=? ORDER BY seq DESC LIMIT 1", (chat["id"],)
                ).fetchone()
                items.append(
                    {
                        **self._agent_info(chat),
                        "updated_at": chat["updated"],
                        **(
                            {
                                "job_id": row["job_id"],
                                "status": row["state"],
                                "prompt_preview": row["prompt"]
                                .encode()[:120]
                                .decode("utf-8", "ignore"),
                            }
                            if row
                            else {}
                        ),
                    }
                )
            while items:
                more = len(chats) > len(items)
                page = {
                    "status": "ok",
                    "source": "local",
                    "items": items,
                    "has_more": more,
                    "cursor": str(offset + len(items)) if more else None,
                }
                if reply_size(page) <= MAX_REPLY_BYTES:
                    return page
                items.pop()
            return {
                "status": "ok",
                "source": "local",
                "items": [],
                "has_more": False,
                "cursor": None,
            }

    def cancel(self, ctx, chat="", job_id=""):
        project, scope = _identity()
        selected = self._select(ctx, project, scope, chat, job_id)
        with self.condition:
            row = self._turn(selected["job_id"])
            if row["state"] in {"completed", "cancelled"}:
                return self._summary(row)
            self.db.execute("UPDATE turns SET cancel_requested=1 WHERE job_id=?", (row["job_id"],))
            self.db.commit()
            context = self.contexts.get(row["job_id"])
            if context:
                context.cancelled.set()
            self._finish(
                self._turn(row["job_id"]),
                {"status": "cancelled", "submitted": bool(row["attempted"])},
            )
            if not context:
                self._pump()
            self.condition.notify_all()
            return {
                **self._summary(self._turn(row["job_id"])),
                "local_cancel_requested": True,
                "local_wait_stopped": context is None,
                "remote_stop": "unconfirmed" if row["attempted"] else "not_sent",
            }

    def close(self):
        with self.condition:
            if self.closed:
                return
            self.closed = True
            for context in self.contexts.values():
                context.cancelled.set()
            self.condition.notify_all()
        self.scheduler.join()
        for thread in list(self.threads):
            thread.join()
        self.reports.close()
        self.db.close()


def controller(ctx):
    with CONTROLLERS_LOCK:
        key = id(ctx.store)
        found = CONTROLLERS.get(key)
        if found is None:
            found = Sessions(ctx.store)
            CONTROLLERS[key] = found
            if ctx.engine is not None:
                hooks = getattr(ctx.engine.registry, "close_hooks", None)
                if hooks is None:
                    hooks = ctx.engine.registry.close_hooks = []

                def close():
                    found.close()
                    with CONTROLLERS_LOCK:
                        CONTROLLERS.pop(key, None)

                hooks.append(close)
        return found
