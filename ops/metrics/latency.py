"""How long each tool takes: p50, p95 and p99 from the audit logs (item 16b).

  python -m ops.metrics.latency                    the last 24 hours
      --since 7d               a longer look back (30m, 24h, 7d)
      --until 2h               leave out the newest part, to compare periods
      --server cicd            one server (may be repeated)
      --by identity            per caller instead of per tool
      --json                   machine-readable

Lesson: Performance Optimization and Monitoring. Every server writes one audit
line per call with its duration (item 4), so this needs no extra measuring, and
it also covers the time before it existed. The duration is the server's own:
from the call's arrival to its answer, without the agent's side.

Percentiles are nearest-rank: p95 is a duration that a real call took. With
fewer than 20 calls p95 is simply the slowest one, so look at the count first.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import re
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ops.agents.resilience import PORTS

DEFAULT_DIR = "~/.local/state/lm-ops/audit"
_SPAN = re.compile(r"^(\d{1,4})([mhd])$")
_UNIT_S = {"m": 60, "h": 3600, "d": 86400}


def percentile(ordered: list[float], percent: int) -> float:
    """Nearest rank, of an ordered list that isn't empty."""
    return ordered[max(0, math.ceil(len(ordered) * percent / 100) - 1)]


@dataclass
class Row:
    server: str
    name: str  # the tool (or resource, prompt), or the caller
    calls: int = 0
    errors: int = 0
    refused: int = 0  # never ran: no right, frozen, no approval, over a limit
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    slowest_ms: float = 0.0
    times: list[float] = field(default_factory=list, repr=False)

    def finish(self) -> Row:
        self.times.sort()
        if self.times:
            self.p50_ms = percentile(self.times, 50)
            self.p95_ms = percentile(self.times, 95)
            self.p99_ms = percentile(self.times, 99)
            self.slowest_ms = self.times[-1]
        return self


def _files(folder: Path, server: str, start: float) -> Iterator[Path]:
    first = datetime.fromtimestamp(start, timezone.utc).date()
    for path in sorted(folder.glob(f"{server}-*.jsonl.gz")):
        day = path.name.removeprefix(f"{server}-")[:10]
        if day >= first.isoformat():
            yield path
    current = folder / f"{server}.jsonl"
    if current.exists():
        yield current


def calls(
    folder: Path, servers: Iterable[str], start: float, end: float
) -> Iterator[dict[str, Any]]:
    """The audit lines of calls that began logging between the two times."""
    low, high = (
        # As the audit log writes them, so that the texts sort like the times.
        datetime.fromtimestamp(at, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
        for at in (start, end)
    )
    for server in servers:
        for path in _files(folder, server, start):
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8", errors="replace") as lines:
                for line in lines:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue  # cut off by a crash
                    if not isinstance(entry, dict) or "duration_ms" not in entry:
                        continue  # an event, such as a start or a policy reload
                    if low <= str(entry.get("ts", "")) < high:
                        yield entry


def summarize(entries: Iterable[dict[str, Any]], *, by: str = "tool") -> list[Row]:
    rows: dict[tuple[str, str], Row] = {}
    for entry in entries:
        server = str(entry.get("server", "?"))
        name = str(entry.get("target" if by == "tool" else "identity") or "?")
        row = rows.setdefault((server, name), Row(server, name))
        row.calls += 1
        outcome = entry.get("outcome")
        if outcome == "refused":
            row.refused += 1  # it never ran: its time says nothing about the tool
            continue
        row.errors += outcome == "error"
        row.times.append(float(entry["duration_ms"]))
    return sorted(
        (row.finish() for row in rows.values()),
        key=lambda r: (r.server, -r.p95_ms, r.name),
    )


def _ms(value: float) -> str:
    return f"{value:,.0f}" if value >= 10 else f"{value:.1f}"


def render(rows: list[Row], title: str, *, by: str = "tool") -> str:
    if not rows:
        return f"{title}\nNo calls."
    width = max([len(r.name) for r in rows] + [len(by)])
    header = (
        f"{'server':<11} {by:<{width}} {'calls':>6} {'errors':>6} {'refused':>7} "
        f"{'p50 ms':>8} {'p95 ms':>8} {'p99 ms':>8} {'slowest':>8}"
    )
    lines = [title, header, "-" * len(header)]
    previous = None
    for row in rows:
        shown = row.server if row.server != previous else ""
        previous = row.server
        times = (row.p50_ms, row.p95_ms, row.p99_ms, row.slowest_ms)
        numbers = " ".join(f"{_ms(t) if row.times else '-':>8}" for t in times)
        lines.append(
            f"{shown:<11} {row.name:<{width}} {row.calls:>6} {row.errors:>6} "
            f"{row.refused:>7} {numbers}"
        )
    return "\n".join(lines)


def span(text: str) -> float:
    match = _SPAN.match(text)
    if not match or int(match.group(1)) < 1:
        raise argparse.ArgumentTypeError("use a number and m, h or d, such as 24h")
    return int(match.group(1)) * _UNIT_S[match.group(2)]


def main(argv: list[str] | None = None, *, now: float | None = None) -> int:
    servers = sorted(PORTS.values())
    parser = argparse.ArgumentParser(
        prog="python -m ops.metrics.latency", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--since", type=span, default=86400.0, metavar="24h")
    parser.add_argument("--until", type=span, default=0.0, metavar="2h")
    parser.add_argument("--server", action="append", choices=servers)
    parser.add_argument("--by", choices=["tool", "identity"], default="tool")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument(
        "--audit-dir",
        type=Path,
        default=Path(os.environ.get("LM_OPS_AUDIT_DIR") or DEFAULT_DIR).expanduser(),
    )
    args = parser.parse_args(argv)
    now = time.time() if now is None else now
    start, end = now - args.since, now - args.until
    if start >= end:
        parser.error("--since must reach further back than --until")
    if not args.audit_dir.is_dir():
        print(f"No audit logs in {args.audit_dir}.", file=sys.stderr)
        return 2
    rows = summarize(
        calls(args.audit_dir, args.server or servers, start, end), by=args.by
    )
    if args.json:
        found = [{k: v for k, v in asdict(r).items() if k != "times"} for r in rows]
        print(json.dumps(found))
        return 0
    local = [
        datetime.fromtimestamp(at, timezone.utc).astimezone().strftime("%b %d %H:%M")
        for at in (start, end)
    ]
    total = sum(row.calls for row in rows)
    print(render(rows, f"{total} calls, {local[0]} to {local[1]}", by=args.by))
    return 0


if __name__ == "__main__":
    sys.exit(main())
