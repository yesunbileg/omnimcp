"""End-to-end checks for bounded command capture and complete-JSON consumers."""

import json
import sys
from types import SimpleNamespace

import pytest

from omnimcp.adapters import admin, native, shell, system
from omnimcp.core.execution import Context
from omnimcp.core.output import MAX_BYTES, MAX_LINES
from omnimcp.core.registry import Fault
from omnimcp.core.state import Store


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path / "state")
    yield value
    value.close()


def test_small_command_output_is_not_truncated(store):
    result = Context(store).run([sys.executable, "-c", "print('hello')"])
    assert result["status"] == "ok"
    assert result["text"] == "hello\n"
    assert result["truncated"] is False
    assert result["bytes"] == 6


def test_stderr_is_merged_into_the_same_bounded_stream(store):
    code = "import sys; sys.stderr.write('oops\\n')"
    result = Context(store).run([sys.executable, "-c", code])
    assert result["status"] == "ok"
    assert result["text"] == "oops\n"
    assert result["truncated"] is False


def test_large_output_is_bounded_but_the_process_finishes(store):
    code = "import sys; sys.stdout.write('x' * 250000)"
    result = Context(store).run([sys.executable, "-c", code])
    assert result["status"] == "ok"
    assert result["truncated"] is True
    assert result["bytes"] == MAX_BYTES
    artifact = store.path(result["output"]).read_bytes()
    assert len(artifact) == MAX_BYTES


def test_output_exactly_at_the_byte_limit_is_complete(store):
    code = f"import sys; sys.stdout.write('x' * {MAX_BYTES})"
    result = Context(store).run([sys.executable, "-c", code])
    assert result["status"] == "ok"
    assert result["truncated"] is False
    assert result["bytes"] == MAX_BYTES


def test_many_lines_are_cut_at_the_logical_line_limit(store):
    code = "import sys\nfor i in range(2000):\n    sys.stdout.write(f'line {i}\\n')"
    result = Context(store).run([sys.executable, "-c", code])
    assert result["status"] == "ok"
    assert result["truncated"] is True
    artifact = store.path(result["output"]).read_bytes()
    assert artifact.count(b"\n") == MAX_LINES
    assert artifact.endswith(b"line 999\n")


def test_stdout_and_stderr_share_one_line_budget(store):
    code = (
        "import os\n"
        "os.write(1, b''.join(b'out %d\\n' % i for i in range(600)))\n"
        "os.write(2, b''.join(b'err %d\\n' % i for i in range(600)))\n"
    )
    result = Context(store).run([sys.executable, "-c", code])
    assert result["status"] == "ok"
    assert result["truncated"] is True
    artifact = store.path(result["output"]).read_bytes()
    assert artifact.count(b"\n") == MAX_LINES


def _truncated_ctx(store, payload=b'{"partial":'):
    ref = store.put(payload, "command-output")
    result = {
        "status": "ok",
        "exit_code": 0,
        "output": ref,
        "text": payload[:8192].decode("utf-8", "replace"),
        "bytes": len(payload),
        "truncated": True,
    }
    return SimpleNamespace(store=store, run=lambda *args, **kwargs: result)


@pytest.mark.parametrize(
    "call",
    [
        lambda ctx: system.services(ctx),
        lambda ctx: system.logs(ctx),
        lambda ctx: native.storage(ctx),
        lambda ctx: admin.update(ctx, "/etc/example.conf", "revision-1", text="new"),
    ],
)
def test_json_consumers_refuse_truncated_output(store, call):
    with pytest.raises(Fault) as raised:
        call(_truncated_ctx(store))
    assert raised.value.code == "output_limit"
    assert raised.value.details["limit_bytes"] == MAX_BYTES
    assert raised.value.details["limit_lines"] == MAX_LINES


@pytest.mark.parametrize(
    "call",
    [
        lambda ctx: shell.dnd(ctx, True),
        lambda ctx: shell.theme(ctx, "fixture"),
        lambda ctx: shell.brightness(ctx, 50),
    ],
)
def test_shell_verification_rejects_truncated_readback(call):
    results = iter(
        [
            {"status": "ok", "text": "", "truncated": False},
            {"status": "ok", "text": "true", "truncated": True},
            {"status": "ok", "text": "true", "truncated": True},
        ]
    )
    ctx = SimpleNamespace(run=lambda *args, **kwargs: next(results))
    assert call(ctx)["status"] == "verification_failed"


def test_admin_receipt_reads_the_full_artifact_not_the_preview(store):
    receipt = {"verified": True, "revision": "revision-2", "backup": "b" * 9000}
    ref = store.put(json.dumps(receipt).encode(), "command-output")
    result = {
        "status": "ok",
        "exit_code": 0,
        "output": ref,
        "text": "",
        "bytes": 1,
        "truncated": False,
    }
    ctx = SimpleNamespace(store=store, run=lambda *args, **kwargs: result)
    out = admin.update(ctx, "/etc/example.conf", "revision-1", text="new")
    assert out["verified"] is True
    assert out["undo"]["params"]["restore"] == "b" * 9000
