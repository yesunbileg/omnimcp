#!/usr/bin/env python3
"""Measure schema bytes/local gateway overhead, or evaluate actual paired model traces.

Legacy trace JSONL (``--traces``): task, profile (legacy/compact), model, client,
initial_state, success, components={schema,discovery,arguments,results,screenshots,
retries} (actual token counts), round_trips. Do not substitute byte or character
estimates for tokens.

Per-client trace JSONL (``--client-traces``): task, profile (baseline/gateway),
model, client, initial_state, success, round_trips, wall_time_s, and measured
input_tokens or token components. Each client is evaluated separately
over the 20 benchmark tasks and one no-tool "Сайн уу" session. The startup target
(>=90% token reduction) is reported separately from the 50% per-task gate.
"""

import argparse
import asyncio
import json
import math
import statistics
import tempfile
import time
from pathlib import Path

COMPONENTS = {"schema", "discovery", "arguments", "results", "screenshots", "retries"}
TASKS_FILE = Path(__file__).parents[1] / "docs/benchmark-tasks.json"
CLIENTS = ("codex", "opencode")
HELLO_TASK = "Сайн уу"
HELLO_ALIASES = {"hello", HELLO_TASK}
STARTUP_TARGET = 0.90
REDUCTION_TARGET = 0.50
WARM_P95_TARGET_MS = 100.0


def local():
    from omnimcp import compact, gateway, server
    from omnimcp.core.engine import Engine
    from omnimcp.core.execution import Context
    from omnimcp.core.registry import Registry
    from omnimcp.core.state import Store, encode

    async def schemas():
        result = {}
        for name, app in [
            ("legacy", server.build_app()),
            ("compact", compact.build_app()),
            ("gateway", gateway.build_app()),
        ]:
            tools = await app.list_tools()
            result[name] = {
                "tools": len(tools),
                "bytes": len(encode([t.model_dump(exclude_none=True) for t in tools]).encode()),
            }
        return result

    result = {"schema": asyncio.run(schemas()), "token_benchmark": "not_measured"}
    with tempfile.TemporaryDirectory(prefix="aos-bench-") as temp:
        store = Store(Path(temp))
        registry = Registry()

        def echo(ctx):
            return {"status": "ok", "value": 1}

        registry.add("bench.echo", echo, readonly=True)
        engine = Engine(registry, store)
        ctx = Context(store)
        overhead = []
        for _ in range(200):
            start = time.perf_counter_ns()
            echo(ctx)
            backend = time.perf_counter_ns() - start
            start = time.perf_counter_ns()
            assert engine.request({"op": "observe", "action": "bench.echo"})["status"] == "ok"
            overhead.append((time.perf_counter_ns() - start - backend) / 1e6)
        overhead.sort()
        result["engine_overhead_ms"] = {
            "p50": statistics.median(overhead),
            "p95": overhead[int(0.95 * len(overhead)) - 1],
            "includes": "validation, dispatch, SQLite event; excludes socket/MCP",
        }
        engine.close()
        store.close()
    return result


def compare(path):
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    pairs = {}
    for row in rows:
        if type(row.get("success")) is not bool:
            raise ValueError("success must be a boolean, not a truthy string.")
        if type(row.get("round_trips")) is not int or row["round_trips"] < 0:
            raise ValueError("round_trips must be a nonnegative integer.")
        if set(row.get("components", {})) != COMPONENTS:
            raise ValueError("Include every actual tool token component in each trace.")
        if any(type(v) is not int or v < 0 for v in row["components"].values()):
            raise ValueError("Token counts must be nonnegative integers.")
        key = (row["task"], row["model"], row["client"], row["initial_state"])
        profiles = pairs.setdefault(key, {})
        if row["profile"] in profiles:
            raise ValueError("Duplicate profile for paired task.")
        profiles[row["profile"]] = row
    expected = {
        r["id"]
        for r in json.loads((Path(__file__).parents[1] / "docs/benchmark-tasks.json").read_text())
    }
    if (
        len(pairs) != len(expected)
        or len({(key[1], key[2]) for key in pairs}) != 1
        or {key[0] for key in pairs} != expected
        or any(set(p) != {"legacy", "compact"} for p in pairs.values())
    ):
        raise ValueError("Need matched baseline and compact traces for all 20 tasks.")
    token_reductions, trip_reductions = [], []
    success = {"legacy": 0, "compact": 0}
    for profiles in pairs.values():
        old, new = profiles["legacy"], profiles["compact"]
        before, after = sum(old["components"].values()), sum(new["components"].values())
        if before <= 0 or old["round_trips"] <= 0:
            raise ValueError("Baseline token counts and round trips must be positive.")
        token_reductions.append(1 - after / before)
        trip_reductions.append(1 - new["round_trips"] / old["round_trips"])
        for name in success:
            success[name] += bool(profiles[name]["success"])
    tokens, trips = statistics.median(token_reductions), statistics.median(trip_reductions)
    return {
        "pairs": len(pairs),
        "median_token_reduction": tokens,
        "median_round_trip_reduction": trips,
        "success": success,
        "trace_gate_passed": tokens >= 0.5
        and trips >= 0.5
        and success["compact"] >= success["legacy"],
        "default_switch_requires": "trace gate plus live correctness and gateway/socket p95 checks",
    }


def _trace_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _load_evidence(value):
    if value is None or isinstance(value, (bool, dict)):
        return value
    return json.loads(Path(value).read_text())


def _live_checks_passed(payload):
    """Read the recorded live Hyprland/Brave result without inventing one."""
    if isinstance(payload, bool):
        return payload
    if not isinstance(payload, dict):
        return None
    for key in ("passed", "ok", "live_checks_passed"):
        if isinstance(payload.get(key), bool):
            return payload[key]
    checks = payload.get("checks")
    if isinstance(checks, (dict, list)) and checks:
        items = checks.values() if isinstance(checks, dict) else checks
        values = [_live_checks_passed(item) for item in items]
        if all(value is not None for value in values):
            return all(values)
    return None


def _warm_p95(payload):
    if payload is None:
        return None
    if not isinstance(payload, dict) or "p95_ms" not in payload:
        raise ValueError("Warm benchmark evidence must contain p95_ms.")
    value = payload["p95_ms"]
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("Warm benchmark p95_ms must be a nonnegative number.")
    return float(value)


def _client_trace_groups(path, clients):
    expected_tasks = {r["id"] for r in json.loads(TASKS_FILE.read_text())}
    groups = {}
    models = {}
    token_sources = {}
    for row in _trace_rows(path):
        client = row.get("client")
        if client not in CLIENTS:
            raise ValueError(f"Client trace has unknown client {client!r}; expected {CLIENTS}.")
        if client not in clients:
            continue
        profile = row.get("profile")
        if profile not in {"baseline", "gateway"}:
            raise ValueError("Client traces require baseline and gateway profiles.")
        if type(row.get("success")) is not bool:
            raise ValueError("success must be a boolean, not a truthy string.")
        if type(row.get("round_trips")) is not int or row["round_trips"] < 0:
            raise ValueError("round_trips must be a nonnegative integer.")
        if "input_tokens" in row:
            tokens = row["input_tokens"]
            if type(tokens) is not int or tokens < 0:
                raise ValueError("input_tokens must be a nonnegative integer.")
        if "components" in row or "input_tokens" not in row:
            if set(row.get("components", {})) != COMPONENTS:
                raise ValueError("Include input_tokens or every actual tool token component.")
            if any(type(v) is not int or v < 0 for v in row["components"].values()):
                raise ValueError("Token counts must be nonnegative integers.")
        has_model_input = "input_tokens" in row
        if token_sources.setdefault(client, has_model_input) != has_model_input:
            raise ValueError(f"Use a consistent token counter for {client!r}.")
        wall = row.get("wall_time_s")
        if type(wall) not in (int, float) or not math.isfinite(wall) or wall < 0:
            raise ValueError("wall_time_s must be a nonnegative number.")
        model = row.get("model")
        if not isinstance(model, str) or not model:
            raise ValueError("Every client trace needs a model.")
        initial = row.get("initial_state")
        if not isinstance(initial, str) or not initial:
            raise ValueError("Every client trace needs an initial_state.")
        task = row.get("task")
        if not isinstance(task, str) or not task:
            raise ValueError("Every client trace needs a task.")
        no_tool = row.get("no_tool")
        if no_tool is not None and type(no_tool) is not bool:
            raise ValueError("no_tool must be a boolean when present.")
        if task in HELLO_ALIASES or no_tool is True:
            if no_tool is False:
                raise ValueError("The hello session must be no-tool.")
            task = HELLO_TASK
        if models.setdefault(client, model) != model:
            raise ValueError(f"Client {client!r} must use one model for every trace.")
        group = groups.setdefault((client, task), {})
        if profile in group:
            raise ValueError("Duplicate profile for paired client task.")
        group[profile] = row

    found_clients = {client for client, _ in groups}
    if found_clients != set(clients):
        raise ValueError(
            "Need matched baseline and gateway traces for every requested client; "
            f"requested={sorted(clients)}, found={sorted(found_clients)}."
        )
    wanted = expected_tasks | {HELLO_TASK}
    for client in clients:
        tasks = {task for found, task in groups if found == client}
        missing = wanted - tasks
        unexpected = tasks - wanted
        if missing or unexpected:
            raise ValueError(
                f"Client {client!r} needs all 20 tasks and one no-tool {HELLO_TASK!r} "
                f"session; missing={sorted(missing)}, unexpected={sorted(unexpected)}."
            )
    for (client, task), group in groups.items():
        if set(group) != {"baseline", "gateway"}:
            raise ValueError("Need matched baseline and gateway traces for every client task.")
        old, new = group["baseline"], group["gateway"]
        if old["model"] != new["model"]:
            raise ValueError(f"Model mismatch for {client}/{task}.")
        if old["initial_state"] != new["initial_state"]:
            raise ValueError(f"Initial-state mismatch for {client}/{task}.")
        if task == HELLO_TASK:
            if old["round_trips"] or new["round_trips"]:
                raise ValueError("The no-tool hello session must have zero round trips.")
            if not old["success"] or not new["success"]:
                raise ValueError("The no-tool hello session must succeed.")
            if any(
                value
                for row in (old, new)
                for name, value in row.get("components", {}).items()
                if name != "schema"
            ):
                raise ValueError("The no-tool hello session may only count schema tokens.")
    return groups, expected_tasks


def _model_input(row):
    if "input_tokens" in row:
        return row["input_tokens"]
    return sum(row["components"].values())


def _client_report(client, groups, expected_tasks, live, warm):
    tasks = {task: group for (found, task), group in groups.items() if found == client}
    token_reductions, call_reductions, wall_reductions = [], [], []
    success = {"baseline": 0, "gateway": 0}
    wall = {"baseline": 0.0, "gateway": 0.0}
    for task in sorted(expected_tasks):
        old, new = tasks[task]["baseline"], tasks[task]["gateway"]
        before, after = _model_input(old), _model_input(new)
        if before <= 0 or old["round_trips"] <= 0:
            raise ValueError("Baseline token counts and round trips must be positive.")
        token_reductions.append(1 - after / before)
        call_reductions.append(1 - new["round_trips"] / old["round_trips"])
        if old["wall_time_s"] > 0:
            wall_reductions.append(1 - new["wall_time_s"] / old["wall_time_s"])
        for name in success:
            success[name] += bool(tasks[task][name]["success"])
        wall["baseline"] += old["wall_time_s"]
        wall["gateway"] += new["wall_time_s"]

    hello = tasks[HELLO_TASK]
    startup_from_schema = all("components" in row for row in hello.values())
    if startup_from_schema:
        startup_before = hello["baseline"]["components"]["schema"]
        startup_after = hello["gateway"]["components"]["schema"]
    else:
        startup_before = _model_input(hello["baseline"])
        startup_after = _model_input(hello["gateway"])
    if startup_before <= 0:
        raise ValueError("Baseline no-tool hello-session tokens must be positive.")
    startup_reduction = 1 - startup_after / startup_before

    tokens, calls = statistics.median(token_reductions), statistics.median(call_reductions)
    live_passed = _live_checks_passed(live)
    p95 = _warm_p95(warm)
    blockers = []
    if tokens < REDUCTION_TARGET:
        blockers.append("median token reduction is below 50%")
    if calls < REDUCTION_TARGET:
        blockers.append("median call reduction is below 50%")
    if success["gateway"] < success["baseline"]:
        blockers.append("success rate regressed")
    if live_passed is not True:
        blockers.append("live Hyprland/Brave checks are not recorded as passed")
    if p95 is None:
        blockers.append("warm gateway p95 is not recorded")
    elif p95 >= WARM_P95_TARGET_MS:
        blockers.append(f"warm gateway p95 {p95:.2f} ms is not below 100 ms")

    trace_gate = (
        tokens >= REDUCTION_TARGET
        and calls >= REDUCTION_TARGET
        and success["gateway"] >= success["baseline"]
    )
    return {
        "pairs": len(expected_tasks),
        "median_token_reduction": tokens,
        "median_call_reduction": calls,
        "median_wall_time_reduction": (
            statistics.median(wall_reductions) if wall_reductions else None
        ),
        "success": {**success, "regression": success["gateway"] < success["baseline"]},
        "wall_time_s": wall,
        "startup": {
            "session": f"no-tool {HELLO_TASK}",
            "token_source": "schema" if startup_from_schema else "model_input",
            "baseline_tokens": startup_before,
            "gateway_tokens": startup_after,
            "token_reduction": startup_reduction,
            "target": STARTUP_TARGET,
            "met": startup_reduction >= STARTUP_TARGET,
        },
        "live_checks_passed": live_passed,
        "warm_p95_ms": p95,
        "trace_gate_passed": trace_gate,
        "qualified": trace_gate
        and live_passed is True
        and p95 is not None
        and p95 < WARM_P95_TARGET_MS,
        "blockers": blockers,
    }


def evaluate(path, *, live_checks=None, warm=None, clients=CLIENTS):
    """Route paired traces by profile: baseline/gateway or legacy/compact."""
    profiles = {row.get("profile") for row in _trace_rows(path)}
    if profiles & {"baseline", "gateway"}:
        return compare_clients(path, live_checks=live_checks, warm=warm, clients=clients)
    if live_checks is not None or warm is not None:
        raise ValueError("Live-check and warm-p95 evidence require baseline/gateway traces.")
    return compare(path)


def compare_clients(path, *, live_checks=None, warm=None, clients=CLIENTS):
    """Evaluate Codex and OpenCode separately from actual baseline/gateway traces."""
    clients = tuple(clients)
    if not clients:
        raise ValueError("Select at least one client.")
    if not set(clients) <= set(CLIENTS):
        raise ValueError(f"Clients must be drawn from {CLIENTS}.")
    groups, expected_tasks = _client_trace_groups(path, clients)
    live = _load_evidence(live_checks)
    warm_payload = _load_evidence(warm)
    reports = {
        client: _client_report(client, groups, expected_tasks, live, warm_payload)
        for client in clients
    }
    return {
        "mode": "client-paired",
        "clients": reports,
        "criteria": {
            "tasks_per_client": len(expected_tasks),
            "hello_session": f"one no-tool {HELLO_TASK} session per client",
            "median_token_reduction": f">= {REDUCTION_TARGET:.0%}",
            "median_call_reduction": f">= {REDUCTION_TARGET:.0%}",
            "success": "gateway must not regress from baseline",
            "startup_token_reduction": f">= {STARTUP_TARGET:.0%} (reported separately)",
            "live_checks": "must be recorded as passed",
            "warm_gateway_p95_ms": f"< {WARM_P95_TARGET_MS:g}",
        },
        "all_clients_qualified": all(report["qualified"] for report in reports.values()),
        "default_switch_requires": (
            "each client separately: >=50% median token and call reductions, no success "
            "regression, live checks passed and warm gateway p95 <100 ms; incomplete "
            "evidence leaves gateway optional for that client"
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--traces",
        type=Path,
        help="Paired trace JSONL; baseline/gateway or legacy/compact is detected.",
    )
    parser.add_argument(
        "--client-traces", type=Path, help="Codex/OpenCode baseline/gateway paired trace JSONL."
    )
    parser.add_argument("--clients", default=",".join(CLIENTS), help="Comma-separated clients.")
    parser.add_argument("--live-checks", type=Path, help="Recorded live check evidence JSON.")
    parser.add_argument("--warm", type=Path, help="gateway_benchmark.py output JSON.")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.traces and args.client_traces:
        parser.error("--traces and --client-traces are mutually exclusive")
    if not args.traces and not args.client_traces:
        if args.live_checks or args.warm:
            parser.error("--live-checks/--warm require paired traces")
        result = local()
    else:
        selected = tuple(value.strip() for value in args.clients.split(",") if value.strip())
        if not selected or any(value not in CLIENTS for value in selected):
            parser.error(f"--clients must contain only {', '.join(CLIENTS)}")
        if args.client_traces:
            result = compare_clients(
                args.client_traces,
                live_checks=args.live_checks,
                warm=args.warm,
                clients=selected,
            )
        else:
            result = evaluate(
                args.traces,
                live_checks=args.live_checks,
                warm=args.warm,
                clients=selected,
            )
    value = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(value + "\n")
    print(value)
