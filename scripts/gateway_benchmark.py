#!/usr/bin/env python3
"""Measure warmed gateway MCP stdio + socket overhead on an isolated worker.

The candidate is run with ``sys.executable -m omnimcp --profile gateway`` and a
private worker state directory/socket. The measurement calls the gateway's
``execute_script`` tool with ``op="observe"`` and reports both the full round trip
and overhead above the worker's handler duration.
"""

import argparse
import asyncio
import json
import math
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROFILE = "gateway"
TARGET_P95_MS = 100.0
MAX_REPLY = 1024 * 1024


def worker_env(root: Path) -> dict[str, str]:
    """Isolate the worker from the user's config, state, socket and browser."""
    env = {
        **os.environ,
        "OMNIMCP_STATE_DIR": str(root / "state"),
        "OMNIMCP_SOCKET": str(root / "worker.sock"),
        "OMNIMCP_PROFILE": PROFILE,
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_STATE_HOME": str(root / "xdg-state"),
    }
    for key in (
        "OMNIMCP_READONLY",
        "OMNIMCP_DRYRUN",
        "OMNIMCP_BROWSER_COMMAND",
        "OMNIMCP_BROWSER_DEBUG_ENDPOINT",
    ):
        env.pop(key, None)
    return env


def candidate_command() -> list[str]:
    return [sys.executable, "-m", "omnimcp", "--profile", PROFILE]


def _rpc(path: Path, request: dict, timeout: float = 10.0) -> dict:
    raw = (json.dumps(request) + "\n").encode()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(raw)
        with sock.makefile("rb") as stream:
            reply = stream.readline(MAX_REPLY)
    if not reply.endswith(b"\n"):
        raise RuntimeError("Invalid or oversized worker reply.")
    return json.loads(reply)


def start_worker(env: dict[str, str], timeout: float = 15.0) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-m", "omnimcp.core.worker"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    path = Path(env["OMNIMCP_SOCKET"])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate()
            detail = err.decode(errors="replace") or out.decode(errors="replace")
            raise RuntimeError(f"Isolated worker exited: {detail}")
        if path.exists():
            try:
                if "items" in _rpc(path, {"op": "discover", "limit": 1}, timeout=0.5):
                    return proc
            except (OSError, ValueError):
                pass
        time.sleep(0.02)
    stop_worker(proc)
    raise RuntimeError("Isolated worker startup timed out.")


def stop_worker(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    out, err = proc.communicate()
    if b"Traceback" in err:
        raise RuntimeError(err.decode(errors="replace") or out.decode(errors="replace"))


def _drain_events(path: Path) -> int:
    cursor = 0
    while True:
        events = _rpc(path, {"op": "events", "since": cursor, "limit": 100})
        cursor = events["cursor"]
        if not events["more"]:
            return cursor


async def _measure(root: Path, samples: int, warmup: int) -> dict:
    env = worker_env(root)
    proc = start_worker(env)
    try:
        fixture = root / "fixture"
        fixture.write_text("small read fixture")
        path = Path(env["OMNIMCP_SOCKET"])
        cursor = _drain_events(path)
        command = candidate_command()
        params = StdioServerParameters(command=command[0], args=command[1:], env=env)
        values, overhead = [], []
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = [tool.name for tool in (await session.list_tools()).tools]
            if tools != ["discover_tools", "execute_script"]:
                raise RuntimeError(f"Gateway must expose exactly two tools, got {tools}.")
            for index in range(warmup + samples):
                started = time.perf_counter_ns()
                result = await session.call_tool(
                    "execute_script",
                    {
                        "op": "observe",
                        "action": "file.read",
                        "params": {"path": str(fixture)},
                        "fields": ["revision"],
                    },
                )
                elapsed = (time.perf_counter_ns() - started) / 1e6
                if result.isError:
                    raise RuntimeError(f"execute_script failed: {result.content}")
                payload = json.loads(result.content[0].text)
                if payload.get("status") not in (None, "ok"):
                    raise RuntimeError(f"execute_script observe failed: {payload}")
                events = _rpc(path, {"op": "events", "since": cursor, "limit": 100})
                cursor = events["cursor"]
                backend = [
                    event["duration_ms"]
                    for event in events["items"]
                    if event.get("action") == "file.read"
                ]
                if len(backend) != 1:
                    raise RuntimeError(f"Expected one backend event, got {events}.")
                if index >= warmup:
                    values.append(elapsed)
                    overhead.append(max(0.0, elapsed - backend[0]))
    finally:
        stop_worker(proc)
    values.sort()
    overhead.sort()
    index = math.ceil(0.95 * len(values)) - 1
    p95 = values[index]
    return {
        "profile": PROFILE,
        "candidate": "sys.executable -m omnimcp --profile gateway",
        "isolated": True,
        "tools": tools,
        "samples": len(values),
        "warmup": warmup,
        "p50_ms": statistics.median(values),
        "p95_ms": p95,
        "overhead_p95_ms": overhead[index],
        "includes": "MCP stdio/SDK + bridge + Unix socket + validation + handler + SQLite event",
        "backend": "isolated file.read; overhead subtracts measured worker handler duration",
        "target_p95_below_100ms": p95 < TARGET_P95_MS,
    }


async def measure(root: Path | None = None, samples: int = 100, warmup: int = 10) -> dict:
    if root is None:
        with tempfile.TemporaryDirectory(prefix="omnimcp-gateway-") as temp:
            return await _measure(Path(temp), samples, warmup)
    return await _measure(Path(root), samples, warmup)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--warmup", type=int, default=10)
    args = parser.parse_args()
    if args.samples <= 0 or args.warmup < 0:
        parser.error("--samples must be positive and --warmup nonnegative")
    result = json.dumps(asyncio.run(measure(samples=args.samples, warmup=args.warmup)), indent=2)
    print(result)
    if args.output:
        args.output.write_text(result + "\n")
