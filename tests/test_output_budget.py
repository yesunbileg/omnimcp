"""Unit tests for the shared bounded-output budget."""

import json

import pytest

from omnimcp.core.output import MAX_BYTES, MAX_LINES, OutputBudget, complete_json, complete_output
from omnimcp.core.registry import Fault
from omnimcp.core.state import Store


def test_byte_limit_keeps_the_prefix_and_drops_the_rest():
    budget = OutputBudget(max_bytes=5, max_lines=100)
    assert budget.take(b"abc") == b"abc"
    assert budget.take(b"def") == b"de"
    assert budget.truncated is True
    assert budget.captured_bytes == 5
    assert budget.dropped_bytes == 1
    assert budget.take(b"ghi") == b""
    assert budget.dropped_bytes == 4


def test_exact_byte_limit_is_complete():
    budget = OutputBudget(max_bytes=5, max_lines=100)
    assert budget.take(b"abcde") == b"abcde"
    assert budget.truncated is False
    assert budget.take(b"") == b""
    assert budget.truncated is False


def test_line_limit_cuts_before_the_next_logical_line():
    budget = OutputBudget(max_bytes=1000, max_lines=3)
    assert budget.take(b"a\nb\n") == b"a\nb\n"
    assert budget.truncated is False
    assert budget.take(b"c\nd") == b"c\n"
    assert budget.truncated is True
    assert budget.captured_lines == 3
    assert budget.dropped_bytes == 1


def test_line_limit_drops_a_trailing_fragment_on_the_boundary():
    budget = OutputBudget(max_bytes=1000, max_lines=2)
    assert budget.take(b"a\nb\ntail") == b"a\nb\n"
    assert budget.truncated is True
    assert budget.captured_lines == 2


def test_default_line_limit_is_one_thousand_lines():
    budget = OutputBudget()
    data = b"".join(f"line {i}\n".encode() for i in range(MAX_LINES + 20))
    kept = budget.take(data)
    assert kept.count(b"\n") == MAX_LINES
    assert kept.endswith(b"line 999\n")
    assert budget.truncated is True


def test_exact_line_limit_is_complete():
    budget = OutputBudget()
    data = b"".join(f"line {i}\n".encode() for i in range(MAX_LINES))
    assert budget.take(data) == data
    assert budget.truncated is False
    assert budget.captured_lines == MAX_LINES


def test_default_byte_limit_is_one_hundred_thousand_bytes():
    budget = OutputBudget()
    kept = budget.take(b"x" * (MAX_BYTES + 1))
    assert len(kept) == MAX_BYTES
    assert budget.truncated is True


def test_newline_split_across_chunks_still_counts():
    budget = OutputBudget(max_bytes=1000, max_lines=2)
    assert budget.take(b"a\nb") == b"a\nb"
    assert budget.truncated is False
    assert budget.take(b"\n") == b"\n"
    assert budget.truncated is False
    assert budget.take(b"c\n") == b""
    assert budget.truncated is True


def test_complete_output_reads_past_the_8192_byte_preview(tmp_path):
    store = Store(tmp_path / "state")
    payload = json.dumps({"blob": "x" * 20_000}).encode()
    ref = store.put(payload, "command-output")
    result = {
        "status": "ok",
        "output": ref,
        "text": payload[:8192].decode(),
        "truncated": False,
    }
    ctx = type("Ctx", (), {"store": store})()
    assert len(complete_output(ctx, result)) == len(payload)
    assert complete_json(ctx, result)["blob"] == "x" * 20_000
    store.close()


def test_truncated_output_is_an_output_limit_fault(tmp_path):
    store = Store(tmp_path / "state")
    result = {
        "status": "ok",
        "output": store.put(b'{"partial":', "command-output"),
        "truncated": True,
    }
    ctx = type("Ctx", (), {"store": store})()
    with pytest.raises(Fault) as raised:
        complete_json(ctx, result)
    assert raised.value.code == "output_limit"
    assert raised.value.details == {
        "limit_bytes": MAX_BYTES,
        "limit_lines": MAX_LINES,
        "truncated": True,
        "output": result["output"],
    }
    store.close()
