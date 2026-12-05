"""Direct ChatGPT Project requests using an explicitly bootstrapped private session.

HTTP authentication may renew through an isolated calculation runtime; no browser or POST retry.
Raw network responses are never persisted: SSE may contain secret resume tokens.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import stat
import time
import urllib.error
import urllib.request
import uuid
from contextlib import nullcontext
from pathlib import Path

from omnimcp.chatgpt_protocol import (
    is_uuid as _uuid,
)
from omnimcp.chatgpt_protocol import (
    latest_user,
    scope_for,
)
from omnimcp.core.registry import Fault

ORIGIN = "https://chatgpt.com"
MAX_JSON = 16 * 1024 * 1024
MAX_STREAM = 16 * 1024 * 1024
MAX_LINE = 256 * 1024


def session_path() -> Path:
    return Path(
        os.environ.get("OMNIMCP_CHATGPT_SESSION")
        or Path.home() / ".local/state/omnimcp/chatgpt/session.json"
    ).expanduser()


def load_session(consume: bool = False, require_ticket: bool = True) -> dict:
    """Read secrets without following a symlink or exposing parse errors."""
    from omnimcp.chatgpt_private import atomic_session, session_lock

    path = session_path()
    try:
        with (
            session_lock(path) if consume else nullcontext(),
            os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream,
        ):
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size > 128 * 1024
            ):
                raise Fault("authentication_required", "Session must be an owner-only file.")
            value = json.loads(stream.read(128 * 1024 + 1))
            headers = value["headers"]
            tickets = value.get(
                "tickets",
                [
                    {
                        "expires_at": value.get("expires_at"),
                        "headers": {
                            k: v for k, v in headers.items() if k.startswith("openai-sentinel-")
                        },
                    }
                ],
            )
            valid = [
                ticket
                for ticket in tickets
                if isinstance(ticket, dict)
                and isinstance(ticket.get("expires_at"), (float, int))
                and math.isfinite(ticket["expires_at"])
                and ticket["expires_at"] > time.time()
            ]
            if not require_ticket:
                value["headers"] = {
                    k: v for k, v in headers.items() if not k.startswith("openai-sentinel-")
                }
                _validate_session(value, require_ticket=False)
                value.pop("tickets", None)
                value["remaining_tickets"] = len(valid)
                return value
            if not valid:
                raise Fault(
                    "authentication_required", "No unused authentication remains; refresh setup."
                )
            selected = valid[0]
            value["expires_at"] = selected["expires_at"]
            value["headers"] = {
                **{k: v for k, v in headers.items() if not k.startswith("openai-sentinel-")},
                **selected["headers"],
            }
            _validate_session(value)
            remaining = len(valid) - int(consume)
            if consume:
                # Consume before any network mutation; errors must never replay a ticket.
                stored = {
                    **value,
                    "tickets": valid[1:],
                    "headers": {
                        k: v for k, v in headers.items() if not k.startswith("openai-sentinel-")
                    },
                }
                atomic_session(path, stored)
            value.pop("tickets", None)
            value["remaining_tickets"] = remaining
            return value
    except Fault:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise Fault("authentication_required", "Run the browser authentication setup.") from None


def _validate_session(value, require_ticket=True):
    try:
        expires = value["expires_at"]
        headers = value["headers"]
        project = value["project_id"]
        if (
            value.get("version") != 1
            or (
                require_ticket
                and (
                    not isinstance(expires, (float, int))
                    or not math.isfinite(expires)
                    or expires <= time.time()
                )
            )
            or not re.fullmatch(r"g-p-[a-zA-Z0-9]+", project)
            or not isinstance(headers, dict)
            or not isinstance(value["template"], dict)
            or not all(
                isinstance(k, str)
                and isinstance(v, str)
                and "\r" not in k + v
                and "\n" not in k + v
                for k, v in headers.items()
            )
            or not headers.get("authorization")
            or (require_ticket and not headers.get("openai-sentinel-chat-requirements-token"))
        ):
            raise ValueError
        value["headers"] = {
            k: v
            for k, v in headers.items()
            if not k.startswith(":")
            and k.lower() not in {"host", "content-length", "accept-encoding", "x-conduit-token"}
        }
        return value
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Fault(
            "authentication_required", "Session is invalid or expired; refresh setup."
        ) from None


def availability() -> dict:
    try:
        base = load_session(require_ticket=False)
        if base.get("authentication") == "http_vm_v1":
            from omnimcp.chatgpt_auth import runtime_config

            runtime_config(session_path(), base["project_id"])
            return {
                "status": "available",
                "project_id": base["project_id"],
                "authentication": "http_vm_v1",
                "browser_required_at_runtime": False,
            }
        value = load_session()
        return {
            "status": "available",
            "project_id": value["project_id"],
            "expires_in_seconds": max(0, int(value["expires_at"] - time.time())),
            "remaining_tickets": value["remaining_tickets"],
        }
    except Fault as exc:
        return exc.result()


def read_availability() -> dict:
    try:
        session = load_session(require_ticket=False)
        return {"status": "available", "project_id": session["project_id"]}
    except Fault as exc:
        return exc.result()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Transport:
    def __init__(self, session, ctx, deadline):
        self.session, self.ctx, self.deadline = session, ctx, deadline
        jar = session.get("_cookie_jar")
        handlers = [NoRedirect()]
        if jar is not None:
            handlers.append(urllib.request.HTTPCookieProcessor(jar))
        self.opener = urllib.request.build_opener(*handlers)

    def check(self):
        self.ctx.check()
        if time.monotonic() >= self.deadline:
            raise Fault("timeout", "Wait timed out; inspect this chat before sending again.")

    def open(self, path, body=None, extra=None):
        self.check()
        if body is not None and time.time() >= self.session["expires_at"]:
            raise Fault("authentication_required", "Session expired; refresh browser setup.")
        audit = getattr(self.ctx, "chatgpt_http_request", None)
        if audit is not None:
            audit(path, "GET" if body is None else "POST")
        headers = {**self.session["headers"], "Content-Type": "application/json", **(extra or {})}
        request = urllib.request.Request(
            ORIGIN + path,
            headers=headers,
            data=None if body is None else json.dumps(body).encode(),
        )
        try:
            return self.opener.open(
                request,
                timeout=max(
                    0.01,
                    min(
                        15 if body is None else 60,
                        self.deadline - time.monotonic(),
                        self.ctx.deadline - time.monotonic(),
                    ),
                ),
            )
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 401 and self.session.get("authentication") == "http_vm_v1":
                from omnimcp.chatgpt_auth import invalidate

                invalidate(self.ctx, session_path(), self.session, self.deadline)
            status = (
                "authentication_required"
                if code in {401, 403}
                else "rate_limited"
                if code == 429
                else "remote_error"
            )
            raise Fault(status, "ChatGPT rejected the request.", http_status=code) from None
        except TimeoutError:
            raise Fault(
                "timeout", "Network wait timed out; inspect the chat before retrying."
            ) from None
        except (OSError, urllib.error.URLError):
            raise Fault("network_error", "ChatGPT network request failed.") from None

    def read_json(self, path, body=None):
        # GET can be retried safely. A message submission is never replayed.
        for attempt in range(3 if body is None else 1):
            try:
                with self.open(path, body) as response:
                    raw = response.read(MAX_JSON + 1)
                break
            except Fault as exc:
                if (
                    body is None
                    and attempt == 0
                    and exc.code == "authentication_required"
                    and self.session.get("authentication") == "http_vm_v1"
                    and not self.session["headers"].get("openai-sentinel-chat-requirements-token")
                ):
                    from omnimcp.chatgpt_auth import renew

                    fresh = renew(self.ctx, session_path(), self.deadline, integrity=False)
                    if scope_for(fresh) != scope_for(self.session):
                        raise Fault(
                            "project_changed", "Configured Project/account changed during GET."
                        ) from None
                    self.__init__(fresh, self.ctx, self.deadline)
                    continue
                if body is not None or attempt == 2 or exc.code not in {"network_error", "timeout"}:
                    raise
                self.ctx.sleep(0.25)
            except OSError:
                if body is not None or attempt == 2:
                    raise Fault("network_error", "ChatGPT response could not be read.") from None
                self.ctx.sleep(0.25)
        self.check()
        if len(raw) > MAX_JSON:
            raise Fault("output_limit", "ChatGPT response exceeded the size limit.")
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, UnicodeError):
            raise Fault("invalid_response", "ChatGPT returned an invalid response.") from None


def _conversation(transport, conversation_id):
    result = transport.read_json("/backend-api/conversation/" + conversation_id)
    if (
        result.get("gizmo_id") != transport.session["project_id"]
        or result.get("conversation_id") != conversation_id
    ):
        raise Fault("project_mismatch", "Conversation does not belong to the configured Project.")
    if "codex" in str(result.get("conversation_origin", "")).lower():
        raise Fault("wrong_mode", "Codex conversations are not accepted; use a Project chat.")
    return result


def _answer(conversation: dict, submitted_id: str):
    """Only final answers descending from THIS submitted user message are eligible."""
    mapping = conversation.get("mapping", {})
    node = conversation.get("current_node")
    seen, candidates = set(), []
    while isinstance(node, str) and node not in seen and len(seen) < 50000:
        seen.add(node)
        item = mapping.get(node, {})
        message = item.get("message") or {}
        if message.get("id") == submitted_id:
            return candidates[0] if candidates else None
        if message.get("author", {}).get("role") == "user":
            candidates.clear()
        if (
            message.get("author", {}).get("role") == "assistant"
            and message.get("recipient") == "all"
            and message.get("channel") in {None, "final"}
            and message.get("end_turn") is True
            and message.get("status") == "finished_successfully"
            and not message.get("metadata", {}).get("is_visually_hidden_from_conversation")
        ):
            parts = message.get("content", {}).get("parts", [])
            text = "\n".join(part for part in parts if isinstance(part, str))
            if text:
                candidates.append((message["id"], text))
        node = item.get("parent")
    return None


def _store_answer(ctx, encoded):
    # The installed 0.2 worker predates the checkout's bounded-output extension.
    output = getattr(ctx.store, "put_output", None)
    if output is not None:
        return output(encoded, "chatgpt-answer", ctx.job_id)
    return ctx.store.put(encoded, "chatgpt-answer")


def run(ctx, prompt: str, conversation_id: str = "", timeout_s: float = 600) -> dict:
    """Send an explicit task to the configured ChatGPT Project without a browser.
    After initial setup, HTTP mode renews its own login and per-turn verification.
    New calls create separate chats; conversation_id continues the same chat.
    A local timeout/cancellation may leave remote work running. Never blindly resend.
    """
    if (
        not prompt.strip()
        or len(prompt.encode()) > 68000
        or "\0" in prompt
        or not math.isfinite(timeout_s)
        or not 1 <= timeout_s <= 3600
        or (conversation_id and not _uuid(conversation_id))
    ):
        raise Fault("invalid_params", "Provide a prompt, valid chat ID and timeout within 1..3600.")
    submitted = False
    message_id = getattr(ctx, "chatgpt_message_id", "") or str(uuid.uuid4())
    if not _uuid(message_id):
        raise Fault("invalid_params", "Invalid reserved message ID.")
    try:
        deadline = min(ctx.deadline, time.monotonic() + timeout_s)
        base = load_session(require_ticket=False)
        if base.get("authentication") == "http_vm_v1":
            from omnimcp.chatgpt_auth import renew

            session = renew(ctx, session_path(), deadline)
        else:
            session = load_session(consume=True)
        expected_scope = getattr(ctx, "chatgpt_expected_scope", "")
        if expected_scope and expected_scope != scope_for(session):
            raise Fault("project_changed", "Configured Project/account changed before submission.")
        transport = Transport(session, ctx, deadline)
        parent = str(uuid.uuid4())
        if conversation_id:
            existing = _conversation(transport, conversation_id)
            if getattr(ctx, "chatgpt_require_idle", False):
                try:
                    latest = latest_user(existing)
                except Fault as exc:
                    if exc.code != "not_found":
                        raise
                else:
                    if _answer(existing, latest) is None:
                        raise Fault(
                            "conversation_busy", "Previous remote turn has no final answer yet."
                        )
            parent = existing.get("current_node")
            if not isinstance(parent, str) or not parent:
                raise Fault("invalid_response", "Conversation has no current message.")
        body = copy.deepcopy(session["template"])
        for key in ("messages", "conversation_id", "parent_message_id"):
            body.pop(key, None)
        body.update(
            action="next",
            gizmo_id=session["project_id"],
            parent_message_id=parent,
            conversation_mode={"kind": "gizmo_interaction", "gizmo_id": session["project_id"]},
        )
        if conversation_id:
            body["conversation_id"] = conversation_id
        prepare = {
            k: v
            for k, v in body.items()
            if k
            not in {
                "client_contextual_info",
                "turn_attribution",
                "supported_encodings",
                "genui_state_snapshots",
            }
        }
        prepared = transport.read_json("/backend-api/f/conversation/prepare", prepare)
        conduit = prepared.get("conduit_token")
        if not isinstance(conduit, str) or not conduit:
            raise Fault("invalid_response", "Message preparation returned no token.")
        body["messages"] = [
            {
                "id": message_id,
                "author": {"role": "user", "name": None, "metadata": {}},
                "content": {"content_type": "text", "parts": [prompt]},
                "metadata": {},
                "recipient": "all",
                "status": "finished_successfully",
                "create_time": time.time(),
                "end_turn": None,
                "channel": None,
                "weight": 1,
            }
        ]
        # A disconnect cannot prove whether the server accepted the POST. Never retry it.
        submitted = True
        ctx.progress(
            {
                "submitted": True,
                "conversation_id": conversation_id,
                "submitted_message_id": message_id,
            }
        )
        with transport.open(
            "/backend-api/f/conversation",
            body,
            {"x-conduit-token": conduit, "Accept": "text/event-stream"},
        ) as response:
            total, done = 0, False
            while True:
                transport.check()
                raw = response.readline(MAX_LINE + 1)
                total += len(raw)
                if len(raw) > MAX_LINE or total > MAX_STREAM:
                    raise Fault("output_limit", "ChatGPT stream exceeded the size limit.")
                if not raw:
                    break
                if not raw.startswith(b"data:"):
                    continue
                data = raw[5:].strip()
                if data == b"[DONE]":
                    done = True
                    break
                try:
                    event = json.loads(data)
                except (ValueError, UnicodeError):
                    raise Fault(
                        "invalid_response", "ChatGPT returned invalid stream data."
                    ) from None
                if not isinstance(event, dict):
                    continue
                nested = event.get("v") if isinstance(event.get("v"), dict) else {}
                found = event.get("conversation_id") or nested.get("conversation_id")
                if found:
                    if not isinstance(found, str) or not _uuid(found):
                        raise Fault("invalid_response", "Invalid conversation ID in stream.")
                    if conversation_id and conversation_id != found:
                        raise Fault("invalid_response", "Stream returned an unrelated chat ID.")
                    if not conversation_id:
                        conversation_id = found
                        ctx.progress(
                            {
                                "submitted": True,
                                "conversation_id": conversation_id,
                                "submitted_message_id": message_id,
                            }
                        )
                if event.get("error") or nested.get("error") or event.get("type") == "error":
                    raise Fault("remote_error", "ChatGPT reported a generation error.")
        if not conversation_id:
            raise Fault("invalid_response", "No chat ID received; submission outcome is unknown.")
        if not done:
            raise Fault(
                "interrupted", "Response stream ended early; inspect the chat before retrying."
            )
        return {
            "status": "ok",
            "stream_done": True,
            "submitted": True,
            "conversation_id": conversation_id,
            "submitted_message_id": message_id,
        }
    except Fault as exc:
        return {
            **exc.result(),
            "conversation_id": conversation_id,
            "submitted_message_id": message_id,
            "submitted": submitted,
        }
    except TimeoutError:
        return {
            "status": "timeout",
            "message": "Wait timed out; inspect chat before retrying.",
            "conversation_id": conversation_id,
            "submitted_message_id": message_id,
            "submitted": submitted,
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError, urllib.error.URLError):
        return {
            "status": "invalid_response",
            "message": "ChatGPT response could not be read.",
            "conversation_id": conversation_id,
            "submitted_message_id": message_id,
            "submitted": submitted,
        }


def register(registry):
    from .chatgpt_control import register as register_control

    register_control(registry)
