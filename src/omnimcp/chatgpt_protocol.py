"""Pure validation and bounded UTF-8 results shared by the ChatGPT adapters."""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.parse
import uuid

from omnimcp.core.registry import Fault

MAX_PAGE_BYTES = 12000
MAX_REPLY_BYTES = 14500
MAX_ANSWER_BYTES = 1024 * 1024


def is_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value.lower()
    except (ValueError, AttributeError):
        return False


def scope_for(session: dict) -> str:
    identity = session["project_id"] + ":" + session["headers"].get("chatgpt-account-id", "")
    return hashlib.sha256(identity.encode()).hexdigest()


def conversation_id(reference: str, project: str) -> str:
    if is_uuid(reference):
        return reference.lower()
    if not reference.startswith(("https:", "http:")):
        return ""
    parsed = urllib.parse.urlsplit(reference)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "chatgpt.com"
        or parsed.query
        or parsed.fragment
    ):
        raise Fault("invalid_params", "Use an ordinary chatgpt.com chat link.")
    parts = parsed.path.strip("/").split("/")
    if len(parts) == 2 and parts[0] == "c" and is_uuid(parts[1]):
        return parts[1].lower()
    if (
        len(parts) == 4
        and parts[0] == "g"
        and parts[2] == "c"
        and (parts[1] == project or parts[1].startswith(project + "-"))
        and is_uuid(parts[3])
    ):
        return parts[3].lower()
    raise Fault("project_mismatch", "Chat link does not match the configured Project.")


def latest_user(conversation: dict) -> str:
    mapping = conversation.get("mapping", {})
    node, seen = conversation.get("current_node"), set()
    while isinstance(node, str) and node not in seen and len(seen) < 50000:
        seen.add(node)
        item = mapping.get(node, {})
        message = item.get("message") or {}
        if message.get("author", {}).get("role") == "user" and is_uuid(message.get("id", "")):
            return message["id"]
        node = item.get("parent")
    raise Fault("not_found", "No user turn exists in this chat.")


def decode_cursor(cursor: str, job_id: str = "") -> tuple[str, int, str]:
    if not cursor:
        return job_id, 0, ""
    try:
        if len(cursor) > 1024:
            raise ValueError
        value = json.loads(base64.urlsafe_b64decode(cursor + "=" * ((-len(cursor)) % 4)))
        if (
            not isinstance(value, dict)
            or set(value) != {"job", "offset", "sha256"}
            or not isinstance(value["job"], str)
            or type(value["offset"]) is not int
            or value["offset"] < 0
            or not isinstance(value["sha256"], str)
        ):
            raise ValueError
        if job_id and value["job"] != job_id:
            raise ValueError
        return value["job"], value["offset"], value["sha256"]
    except (ValueError, TypeError, KeyError):
        raise Fault("invalid_params", "Invalid answer cursor.") from None


def _encode_cursor(job: str, offset: int, digest: str) -> str:
    value = json.dumps(
        {"job": job, "offset": offset, "sha256": digest}, separators=(",", ":")
    ).encode()
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def utf8_prefix(raw: bytes, limit: int) -> str:
    return raw[:limit].decode("utf-8", "ignore")


def reply_size(value: dict) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


def answer_page(summary: dict, raw: bytes, position: int, stamp: str, length: int) -> dict:
    digest = hashlib.sha256(raw).hexdigest()
    if (stamp and stamp != digest) or not 0 <= position <= len(raw):
        raise Fault("invalid_params", "Answer cursor is stale or outside the answer.")
    try:
        raw[:position].decode("utf-8")
    except UnicodeError:
        raise Fault("invalid_params", "Cursor is not at a UTF-8 character boundary.") from None
    take = min(length, len(raw) - position)
    while True:
        text = utf8_prefix(raw[position : position + take], take)
        following = position + len(text.encode())
        page = {
            **summary,
            "answer": text,
            "answer_bytes": len(raw),
            "has_more": following < len(raw),
        }
        if page["has_more"]:
            page["cursor"] = _encode_cursor(summary["job_id"], following, digest)
        if reply_size(page) <= MAX_REPLY_BYTES:
            if not text and page["has_more"]:
                raise Fault("invalid_params", "length cannot fit the next UTF-8 character.")
            return page
        take = max(1, int(take * 0.75))
