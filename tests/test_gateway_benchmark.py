"""Focused tests for the paired trace evaluators and the isolated gateway benchmark."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


benchmark = _load("benchmark")
gateway_benchmark = _load("gateway_benchmark")


def _task_ids():
    return [row["id"] for row in json.loads((ROOT / "docs/benchmark-tasks.json").read_text())]


def _components(tokens):
    return {name: tokens if name == "schema" else 0 for name in benchmark.COMPONENTS}


def _legacy_row(task, profile, tokens, calls):
    return {
        "task": task,
        "profile": profile,
        "model": "test-model",
        "client": "test-client",
        "initial_state": f"state-{task}",
        "success": True,
        "components": _components(tokens),
        "round_trips": calls,
    }


def _row(
    task,
    client,
    profile,
    *,
    tokens=100,
    calls=2,
    success=True,
    wall=10.0,
    no_tool=False,
    model="test-model",
    state=None,
):
    return {
        "task": task,
        "client": client,
        "profile": profile,
        "model": model,
        "initial_state": state or f"state-{task}",
        "success": success,
        "components": _components(tokens),
        "round_trips": calls,
        "wall_time_s": wall,
        "no_tool": no_tool,
    }


def _client_rows(*, hello_gateway_tokens=100, model="test-model"):
    rows = []
    for client in ("codex", "opencode"):
        for task in _task_ids():
            rows.append(_row(task, client, "baseline", model=model))
            rows.append(_row(task, client, "gateway", tokens=40, calls=1, wall=4.0, model=model))
        rows.append(
            _row(
                benchmark.HELLO_TASK,
                client,
                "baseline",
                tokens=1000,
                calls=0,
                wall=1.0,
                no_tool=True,
                model=model,
            )
        )
        rows.append(
            _row(
                benchmark.HELLO_TASK,
                client,
                "gateway",
                tokens=hello_gateway_tokens,
                calls=0,
                wall=1.0,
                no_tool=True,
                model=model,
            )
        )
    return rows


def _write(tmp_path, rows, name="traces.jsonl"):
    path = tmp_path / name
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def _evidence():
    return {"passed": True}, {"p95_ms": 12.5}


def test_legacy_trace_evaluator_is_preserved(tmp_path):
    rows = []
    for task in _task_ids():
        rows.append(_legacy_row(task, "legacy", 100, 2))
        rows.append(_legacy_row(task, "compact", 40, 1))
    result = benchmark.compare(_write(tmp_path, rows))
    assert result["pairs"] == 20
    assert result["median_token_reduction"] == pytest.approx(0.6)
    assert result["median_round_trip_reduction"] == pytest.approx(0.5)
    assert result["trace_gate_passed"] is True


def test_client_evaluator_reports_codex_and_opencode_separately(tmp_path):
    live, warm = _evidence()
    result = benchmark.compare_clients(
        _write(tmp_path, _client_rows()), live_checks=live, warm=warm
    )
    assert result["mode"] == "client-paired"
    assert result["all_clients_qualified"] is True
    for client in ("codex", "opencode"):
        report = result["clients"][client]
        assert report["pairs"] == 20
        assert report["median_token_reduction"] == pytest.approx(0.6)
        assert report["median_call_reduction"] == pytest.approx(0.5)
        assert report["median_wall_time_reduction"] == pytest.approx(0.6)
        assert report["success"] == {"baseline": 20, "gateway": 20, "regression": False}
        assert report["startup"]["token_reduction"] == pytest.approx(0.9)
        assert report["startup"]["met"] is True
        assert report["trace_gate_passed"] is True
        assert report["qualified"] is True
        assert report["blockers"] == []


def test_traces_entry_auto_detects_client_and_legacy_modes(tmp_path):
    live, warm = _evidence()
    client = benchmark.evaluate(
        _write(tmp_path, _client_rows(), "client.jsonl"), live_checks=live, warm=warm
    )
    assert client["mode"] == "client-paired"

    rows = []
    for task in _task_ids():
        rows.append(_legacy_row(task, "legacy", 100, 2))
        rows.append(_legacy_row(task, "compact", 40, 1))
    legacy = benchmark.evaluate(_write(tmp_path, rows, "legacy.jsonl"))
    assert legacy["pairs"] == 20
    with pytest.raises(ValueError, match="require baseline/gateway"):
        benchmark.evaluate(_write(tmp_path, rows, "legacy2.jsonl"), warm=warm)


def test_one_client_can_be_evaluated_from_combined_traces(tmp_path):
    live, warm = _evidence()
    result = benchmark.compare_clients(
        _write(tmp_path, _client_rows()), live_checks=live, warm=warm, clients=("codex",)
    )
    assert list(result["clients"]) == ["codex"]
    assert result["clients"]["codex"]["qualified"] is True


def test_client_trace_accepts_provider_reported_model_input(tmp_path):
    live, warm = _evidence()
    rows = _client_rows(hello_gateway_tokens=50)
    for row in rows:
        row["input_tokens"] = sum(row.pop("components").values())
    result = benchmark.compare_clients(_write(tmp_path, rows), live_checks=live, warm=warm)
    report = result["clients"]["codex"]
    assert report["median_token_reduction"] == pytest.approx(0.6)
    assert report["startup"]["token_source"] == "model_input"
    assert report["startup"]["token_reduction"] == pytest.approx(0.95)


def test_startup_target_is_reported_separately_from_the_50_percent_gate(tmp_path):
    live, warm = _evidence()
    result = benchmark.compare_clients(
        _write(tmp_path, _client_rows(hello_gateway_tokens=150)),
        live_checks=live,
        warm=warm,
    )
    report = result["clients"]["codex"]
    assert report["startup"]["token_reduction"] == pytest.approx(0.85)
    assert report["startup"]["met"] is False
    assert report["trace_gate_passed"] is True
    assert report["qualified"] is True


def test_missing_live_or_warm_evidence_keeps_gateway_optional(tmp_path):
    result = benchmark.compare_clients(_write(tmp_path, _client_rows()))
    report = result["clients"]["codex"]
    assert report["trace_gate_passed"] is True
    assert report["qualified"] is False
    assert any("live" in blocker for blocker in report["blockers"])
    assert any("p95" in blocker for blocker in report["blockers"])


def test_slow_warm_p95_blocks_qualification(tmp_path):
    live, _ = _evidence()
    result = benchmark.compare_clients(
        _write(tmp_path, _client_rows()), live_checks=live, warm={"p95_ms": 100.0}
    )
    report = result["clients"]["codex"]
    assert report["trace_gate_passed"] is True
    assert report["qualified"] is False
    assert any("p95" in blocker for blocker in report["blockers"])


def test_model_mismatch_is_rejected(tmp_path):
    rows = _client_rows()
    for row in rows:
        if row["client"] == "codex" and row["task"] == "01" and row["profile"] == "gateway":
            row["model"] = "different-model"
    with pytest.raises(ValueError, match="one model"):
        benchmark.compare_clients(_write(tmp_path, rows), live_checks={}, warm={})


def test_initial_state_mismatch_is_rejected(tmp_path):
    rows = _client_rows()
    for row in rows:
        if row["client"] == "opencode" and row["task"] == "02" and row["profile"] == "gateway":
            row["initial_state"] = "different-state"
    with pytest.raises(ValueError, match="Initial-state mismatch"):
        benchmark.compare_clients(_write(tmp_path, rows), live_checks={}, warm={})


def test_hello_session_is_required_and_must_be_no_tool(tmp_path):
    rows = [row for row in _client_rows() if row["task"] != benchmark.HELLO_TASK]
    with pytest.raises(ValueError, match="no-tool"):
        benchmark.compare_clients(_write(tmp_path, rows), live_checks={}, warm={})

    rows = _client_rows()
    for row in rows:
        if row["task"] == benchmark.HELLO_TASK:
            row["round_trips"] = 1
    with pytest.raises(ValueError, match="zero round trips"):
        benchmark.compare_clients(_write(tmp_path, rows), live_checks={}, warm={})

    rows = _client_rows()
    for row in rows:
        if row["task"] == benchmark.HELLO_TASK and row["profile"] == "gateway":
            row["components"]["discovery"] = 1
    with pytest.raises(ValueError, match="schema tokens"):
        benchmark.compare_clients(_write(tmp_path, rows), live_checks={}, warm={})


def test_candidate_uses_the_current_interpreter_and_gateway_profile():
    command = gateway_benchmark.candidate_command()
    assert command[0] == sys.executable
    assert command[1:] == ["-m", "omnimcp", "--profile", "gateway"]


def test_warmed_gateway_benchmark_uses_an_isolated_worker(tmp_path):
    result = asyncio.run(gateway_benchmark.measure(tmp_path, samples=5, warmup=2))
    assert result["profile"] == "gateway"
    assert result["isolated"] is True
    assert result["tools"] == ["discover_tools", "execute_script"]
    assert result["samples"] == 5
    assert result["warmup"] == 2
    assert result["p95_ms"] >= 0
    assert result["target_p95_below_100ms"] is (result["p95_ms"] < 100)
    assert not (tmp_path / "worker.sock").exists()
