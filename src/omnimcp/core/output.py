"""Bounded output capture shared by command execution and state quotas.

One operation may retain at most ``MAX_BYTES`` bytes or ``MAX_LINES`` logical
lines, whichever comes first. Callers must keep reading the stream after the
budget is exhausted so the producing process never blocks on a full pipe;
``OutputBudget.take`` drops the excess and records that it did so.

The budget is deliberately independent of :mod:`omnimcp.core.state` so the
store can reuse it for its own quotas without importing the execution layer.
"""

from __future__ import annotations

import json
import threading

from .registry import Fault

MAX_BYTES = 100_000
MAX_LINES = 1_000


class OutputBudget:
    """Accept the bounded prefix of one or more output streams.

    ``take(data)`` returns the bytes that fit and silently drops the rest.
    ``truncated`` becomes true only when bytes are actually discarded, so an
    output that lands exactly on a limit is still reported as complete.
    """

    def __init__(self, max_bytes: int = MAX_BYTES, max_lines: int = MAX_LINES):
        if max_bytes < 0 or max_lines < 0:
            raise ValueError("output limits must be non-negative")
        self.max_bytes = max_bytes
        self.max_lines = max_lines
        self.truncated = False
        self.captured_bytes = 0
        self.captured_lines = 0
        self.dropped_bytes = 0
        self.total_bytes = 0
        self._lock = threading.Lock()

    def take(self, data: bytes) -> bytes:
        """Return the part of ``data`` that fits; drain the rest at the caller."""
        data = bytes(data)
        with self._lock:
            self.total_bytes += len(data)
            if not data:
                return b""
            if self.truncated:
                self.dropped_bytes += len(data)
                return b""

            byte_room = self.max_bytes - self.captured_bytes
            if byte_room <= 0:
                self.truncated = True
                self.dropped_bytes += len(data)
                return b""
            candidate = data[:byte_room]

            line_room = self.max_lines - self.captured_lines
            if line_room <= 0:
                self.truncated = True
                self.dropped_bytes += len(data)
                return b""

            if candidate.count(b"\n") >= line_room:
                # Keep bytes through the last allowed newline. Anything after
                # it would be a new logical line, including a trailing fragment.
                allowed_end = 0
                for _ in range(line_room):
                    allowed_end = candidate.find(b"\n", allowed_end) + 1
                allowed = candidate[:allowed_end]
            else:
                allowed = candidate

            if len(allowed) < len(data):
                self.truncated = True
            self.dropped_bytes += len(data) - len(allowed)
            self.captured_bytes += len(allowed)
            self.captured_lines += allowed.count(b"\n")
            return allowed


def complete_output(ctx, result: dict, *, what: str = "Command output") -> bytes:
    """Read a command's retained output, refusing a truncated result.

    Operations that parse JSON or otherwise need every byte must use this
    helper instead of reading the artifact directly. A truncated capture is
    reported as ``output_limit`` rather than as malformed or partial data.
    """
    if result.get("truncated"):
        raise Fault(
            "output_limit",
            f"{what} exceeded the capture limit "
            f"({MAX_BYTES} bytes or {MAX_LINES} lines); narrow the request.",
            limit_bytes=MAX_BYTES,
            limit_lines=MAX_LINES,
            truncated=True,
            **({"output": result["output"]} if result.get("output") else {}),
        )
    ref = result.get("output")
    if not ref:
        return str(result.get("text", "")).encode("utf-8", "replace")
    return ctx.store.path(ref).read_bytes()


def complete_json(ctx, result: dict, *, what: str = "Command output"):
    """Parse a command's complete JSON output or raise ``output_limit``."""
    return json.loads(complete_output(ctx, result, what=what))
