"""The scenarios, run against one version's servers (ops/bench).

  python .../ops/bench/drive.py CODE_DIR WORK_DIR API_URL CICD_URL GIT_URL

Like launch.py it may run an older `ops`: it uses only what both versions have.
It prints one JSON object: scenario -> numbers.
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

WATCHER = "monitoring-agent-staging"  # a raised limit, for measuring
LOOPER = "operator-console"  # the usual limit


def percentile(values: list[float], percent: int) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * percent / 100) - 1)]


async def drive(work: Path, api: str, cicd: str, git: str) -> dict[str, Any]:
    import httpx2

    from ops.agents.mcp import McpSession
    from ops.agents.resilience import RetryPolicy

    control = httpx2.AsyncClient(trust_env=False)
    once = RetryPolicy(attempts=1)  # the servers are measured, not the retries

    def session(url: str, who: str = WATCHER) -> Any:
        return McpSession(
            url,
            (work / f"{who}.key").read_text().strip(),
            identity=who,
            correlation_id="bench-12345678",
            retry=once,
        )

    async def counters(**params: str) -> dict[str, int]:
        if params:
            return (await control.post(f"{api}/_bench", params=params)).json()
        return (await control.get(f"{api}/_bench")).json()

    async def timed(call: Callable[[], Awaitable[Any]]) -> tuple[float, Any]:
        started = time.perf_counter()
        result = await call()
        return (time.perf_counter() - started) * 1000, result

    async def status(s: Any, branch: str) -> tuple[float, Any]:
        return await timed(lambda: s.call("get_pipeline_status", {"branch": branch}))

    # Agents check each answer against the tool's schema, which costs more than a
    # cached call itself. Where many agents run in this one process, plain HTTP
    # keeps that out of the server's numbers.
    plain = httpx2.AsyncClient(
        trust_env=False,
        timeout=60,
        limits=httpx2.Limits(max_connections=20),
        headers={
            "Authorization": f"Bearer {(work / f'{WATCHER}.key').read_text().strip()}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        },
    )

    async def plain_status(branch: str) -> float:
        arguments = {"branch": branch}
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_pipeline_status", "arguments": arguments},
        }
        ms, response = await timed(lambda: plain.post(cicd, json=request))
        if response.status_code != 200 or response.json()["result"].get("isError"):
            raise RuntimeError(f"get_pipeline_status: {response.text[:200]}")
        return ms

    results: dict[str, Any] = {}

    async with session(cicd) as s:
        before = await counters()
        took = []
        for n in range(8):
            ms, outcome = await status(s, f"first/{n}")
            if not outcome.ok:
                raise RuntimeError(f"get_pipeline_status: {outcome.data}")
            took.append(ms)
        after = await counters()
        results["first"] = {
            "p50_ms": percentile(took, 50),
            "github": (after["requests"] - before["requests"]) / 8,
        }

        # "A minute later": the list of runs has expired, and nothing is new.
        before = await counters()
        took = []
        for n in range(8):
            await status(s, f"again/{n}")
        await asyncio.sleep(2.5)
        middle = await counters()
        for n in range(8):
            took.append((await status(s, f"again/{n}"))[0])
        after = await counters()
        results["unchanged"] = {
            "p50_ms": percentile(took, 50),
            "counted": (after["counted"] - middle["counted"]) / 8,
        }

    before = await counters()
    slowest = []
    for n in range(4):
        group = [plain_status(f"together/{n}") for _ in range(10)]
        slowest.append(max(await asyncio.gather(*group)))
    after = await counters()
    results["together"] = {
        "slowest_ms": percentile(slowest, 50),
        "github": (after["requests"] - before["requests"]) / 4,
    }

    async with session(git) as s:
        before = await counters()
        took = []
        for _ in range(6):
            ms, outcome = await timed(lambda: s.call("get_repo_health", {}))
            if not outcome.ok:
                raise RuntimeError(f"get_repo_health: {outcome.data}")
            took.append(ms)
        after = await counters()
        results["repo_health"] = {
            "p50_ms": percentile(took, 50),
            "counted": (after["counted"] - before["counted"]) / 6,
        }

    async with session(cicd) as s:
        note = {"kind": "note", "summary": "load test"}
        took, ok = [], True
        for _ in range(60):
            ms, outcome = await timed(lambda: s.call("log_audit_event", note))
            ok = ok and outcome.ok
            took.append(ms)
        if ok:
            results["write"] = {"p50_ms": percentile(took, 50)}

    async def short_job() -> None:
        async with session(cicd) as s:
            await status(s, "master")

    await short_job()
    took = [(await timed(short_job))[0] for _ in range(60)]
    results["short_job"] = {
        "p50_ms": percentile(took, 50),
        "p95_ms": percentile(took, 95),
    }

    # Eight agents that never pause, for five seconds.
    took, stop = [], time.perf_counter() + 5

    async def busy(n: int) -> None:
        while time.perf_counter() < stop:
            took.append(await plain_status(f"busy/{n % 3}"))

    await asyncio.gather(*(busy(n) for n in range(8)))
    results["busy"] = {
        "per_s": len(took) / 5,
        "p50_ms": percentile(took, 50),
        "p95_ms": percentile(took, 95),
        "p99_ms": percentile(took, 99),
    }

    # One agent in a loop, with the usual limit.
    async with session(cicd, LOOPER) as s:
        ran = 0
        for _ in range(300):
            _, outcome = await status(s, "master")
            ran += outcome.ok
        results["loop"] = {"asked": 300, "ran": ran}

    # Last: GitHub says stop.
    await counters(limit="on")
    before = await counters()
    async with session(cicd) as s:
        for n in range(20):
            await status(s, f"limited/{n}")
    after = await counters()
    results["limited"] = {"github": after["limited"] - before["limited"]}
    await control.aclose()
    await plain.aclose()
    return results


if __name__ == "__main__":
    sys.path[0] = sys.argv[1]
    print(json.dumps(asyncio.run(drive(Path(sys.argv[2]), *sys.argv[3:6]))))
