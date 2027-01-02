"""Is every server answering, and which circuits are open? (item 16a)

  python -m ops.agents.health                  one look at the five servers
      --watch             again every 2 seconds, until Ctrl+C
      --env-file FILE     an agent's settings, if its servers aren't at the
                          usual addresses
      --json              machine-readable
      --reset cicd        forget that server's failures, so calls go out at once

It sends one GET /healthz to each server, which needs no key and calls nothing
else, and reads the circuit breakers' files. It changes nothing (except with
--reset). Exit 0 when every server answers and no circuit is open, otherwise 1.

The monitoring agent takes the same look every 5 minutes (`look_at`), and there
it counts: a server that nobody calls for hours is noticed too.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ops.agents.resilience import (
    CLOSED,
    HALF_OPEN,
    OPEN,
    PORTS,
    STREAK_S,
    Circuit,
    CircuitBreaker,
    Health,
    check_health,
    connections_dir,
    health_client,
)
from ops.common.settings import ConfigError, load_env

DEFAULT_URLS = {
    name: f"http://127.0.0.1:{port}/mcp" for port, name in sorted(PORTS.items())
}
WATCH_S = 2.0


@dataclass(frozen=True)
class ServerState:
    name: str
    health: Health
    circuit: Circuit

    def down_for(self, now: float) -> float | None:
        """Seconds since it last worked, if it's failing now: the health check,
        or recent calls although the health check passes."""
        since, last = self.circuit.down_since, self.circuit.failed_at
        if since is None or last is None or now - last > STREAK_S:
            return None
        return max(0.0, now - since)


def _any(urls: dict[str, str]) -> str:
    """One address, if all servers are on the same host (one client for all)."""
    hosts = {urlsplit(url).hostname for url in urls.values()}
    return next(iter(urls.values()), "") if len(hosts) == 1 else ""


async def look_at(
    urls: dict[str, str],
    *,
    folder: Path | None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> list[ServerState]:
    """Check every server and tell its circuit breaker."""

    async def one(name: str, url: str) -> ServerState:
        health = await check_health(url, http)
        breaker = CircuitBreaker(url, folder=folder, clock=clock)
        before = breaker.read().state
        if not health.ok:
            breaker.checked(False, health.detail)
        elif before == OPEN:
            breaker.checked(True)
        elif before == HALF_OPEN:
            breaker.worked()  # healthy twice in a row, and no failed call between
        return ServerState(name, health, breaker.read())

    async with health_client(transport, url=_any(urls)) as http:
        return list(await asyncio.gather(*(one(n, u) for n, u in urls.items())))


async def view(urls: dict[str, str], folder: Path) -> list[ServerState]:
    """The same look, without telling the breakers."""

    async def one(name: str, url: str) -> ServerState:
        return ServerState(
            name,
            await check_health(url, http),
            CircuitBreaker(url, folder=folder).read(),
        )

    async with health_client(url=_any(urls)) as http:
        return list(await asyncio.gather(*(one(n, u) for n, u in urls.items())))


def _clock_time(at: float | None) -> str:
    return time.strftime("%H:%M:%S", time.localtime(at)) if at else "-"


def _length(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.0f} min" if seconds < 5400 else f"{seconds / 3600:.1f} h"


def _github_left(quota: dict[str, int | None] | None) -> str:
    """Requests GitHub still allows the server this hour, as of its last answer."""
    if not quota or quota.get("limit") is None:
        return "-"  # it hasn't asked GitHub anything yet
    if quota.get("paused_s"):
        return f"paused {quota['paused_s']} s"
    return f"{quota.get('remaining')}/{quota['limit']}"


def render(states: list[ServerState], now: float) -> str:
    header = (
        f"{'server':<11} {'answers':<25} {'circuit':<10} {'failures':>8}  "
        f"{'down since':<10}  {'next check':<10}  {'GitHub left':<13}  note"
    )
    lines = [header, "-" * len(header)]
    for state in states:
        circuit = state.circuit
        answers = (
            f"yes, {state.health.ms:.0f} ms"
            if state.health.ok
            else f"NO: {state.health.detail}"
        )
        note = ""
        next_check = "-"
        if circuit.state == OPEN:
            wait = (circuit.retry_at or now) - now
            next_check = f"in {wait:.0f} s" if wait > 0 else "next call"
            note = f"calls are refused at once ({circuit.error})"
        elif circuit.state == HALF_OPEN:
            note = "the next answer closes it, the next failure opens it"
        elif circuit.failures:
            note = f"last failure: {circuit.error}"
        elif circuit.recovered_at:
            length = _length(circuit.last_outage_s or 0)
            note = f"back at {_clock_time(circuit.recovered_at)}, after {length}"
        shown = circuit.state.upper() if circuit.state != CLOSED else CLOSED
        lines.append(
            f"{state.name:<11} {answers:<25} {shown:<10} {circuit.failures:>8}  "
            f"{_clock_time(circuit.down_since):<10}  {next_check:<10}  "
            f"{_github_left(state.health.github):<13}  {note}".rstrip()
        )
    return "\n".join(lines)


def _well(states: list[ServerState]) -> bool:
    return all(s.health.ok and s.circuit.state != OPEN for s in states)


def _urls(env_file: Path | None) -> dict[str, str]:
    if env_file is None:
        return DEFAULT_URLS
    env = load_env(env_file, {})
    return {
        name: env.get(f"LM_OPS_{name.upper()}_URL", url)
        for name, url in DEFAULT_URLS.items()
    }


async def run(args: argparse.Namespace) -> int:
    urls, folder = _urls(args.env_file), connections_dir()
    if args.reset:
        CircuitBreaker(urls[args.reset], folder=folder).reset()
        print(f"{args.reset}: failures forgotten, circuit closed.")
        return 0
    while True:
        states = await view(urls, folder)
        if args.json:
            print(json.dumps([asdict(s) for s in states]))
        else:
            if args.watch and sys.stdout.isatty():
                print("\x1b[2J\x1b[H", end="")
            if args.watch:
                print(time.strftime("%Y-%m-%d %H:%M:%S"))
            print(render(states, time.time()), flush=True)
        if not args.watch:
            return 0 if _well(states) else 1
        await asyncio.sleep(WATCH_S)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.agents.health", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--env-file", type=Path, help="KEY=VALUE settings file")
    parser.add_argument("--watch", action="store_true", help="again every 2 seconds")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument(
        "--reset", choices=sorted(DEFAULT_URLS), help="forget a server's failures"
    )
    try:
        return asyncio.run(run(parser.parse_args(argv)))
    except (ConfigError, OSError) as err:
        print(err, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
