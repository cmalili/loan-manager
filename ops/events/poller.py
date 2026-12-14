"""The poller: the event system's fallback channel when webhooks don't arrive.

The dispatcher starts it on a timer (every 2 minutes by default). It is an MCP
client like the agents, with its own read-only identity, `event-poller`: it
asks the `cicd` server for recent finished runs and the `git` server for open
pull requests, and queues what the queue hasn't seen yet. It holds no GitHub
credential of its own.

It remembers how far it got (a cursor in the ops store). The first run only
sets the cursor to "now", so turning the event system on doesn't replay
history. Afterwards it looks at runs and pull requests updated since the
cursor; anything a webhook already queued is skipped by its key.

    python -m ops.events.poller --env-file ~/.config/lm-ops/poller.env [--json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ops.agents.config import load_agent_settings
from ops.agents.mcp import McpSession, SessionError, correlation_id
from ops.common.keys import read_key_file
from ops.common.settings import ConfigError, load_env, raise_problems
from ops.common.store import Store, StoreError, store_settings
from ops.events.config import _WORKFLOW
from ops.events.model import DEFAULT_WORKFLOWS, POLLER, pr_event, run_events
from ops.events.queue import enqueue, get_cursor, known_prs, seen, set_cursor

CURSOR = "github"
LIMIT = 30

Fetch = Callable[[], Awaitable[list[dict[str, Any]]]]


@dataclass
class PollReport:
    correlation_id: str
    started_from_now: bool = False
    runs_checked: int = 0
    prs_checked: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.started_from_now:
            return "first poll: cursor set to now, nothing replayed"
        new = [e for e in self.events if e["new"]]
        text = (
            f"checked {self.runs_checked} run(s) and {self.prs_checked} PR(s); "
            f"queued {len(new)} event(s)"
            + (": " + ", ".join(f"#{e['id']} {e['type']}" for e in new) if new else "")
        )
        if self.errors:
            text += "; errors: " + "; ".join(self.errors)
        return text


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def poll(
    store: Store,
    *,
    list_runs: Fetch,
    list_prs: Fetch,
    workflows: tuple[str, ...],
    default_branch: str,
    cid: str,
) -> PollReport:
    report = PollReport(correlation_id=cid)
    cursor = await get_cursor(store, CURSOR)
    if cursor is None:
        now = _now()
        await set_cursor(store, CURSOR, {"runs_after": now, "prs_after": now})
        report.started_from_now = True
        return report
    runs_after, prs_after = cursor["runs_after"], cursor["prs_after"]

    try:
        runs = await list_runs()
    except (SessionError, KeyError, TypeError) as err:
        report.errors.append(f"runs: {getattr(err, 'message', err)}")
        runs = None
    if runs is not None:
        report.runs_checked = len(runs)
        fresh = [r for r in runs if (r.get("updated_at") or "") > runs_after]
        candidates = [
            event
            for run in fresh
            for event in run_events(
                {
                    **run,
                    "attempt": run.get("attempt"),
                    "head_sha": run.get("commit_sha"),
                },
                source=POLLER,
                workflows=workflows,
                default_branch=default_branch,
            )
        ]
        await _queue(store, candidates, report)
        if fresh:
            runs_after = max(r["updated_at"] for r in fresh)

    try:
        prs = await list_prs()
    except (SessionError, KeyError, TypeError) as err:
        report.errors.append(f"pull requests: {getattr(err, 'message', err)}")
        prs = None
    if prs is not None:
        report.prs_checked = len(prs)
        fresh = [
            p
            for p in prs
            if (p.get("updated_at") or "") > prs_after and not p.get("draft")
        ]
        known = await known_prs(store, *(p["number"] for p in fresh))
        candidates = [
            pr_event(
                p["number"],
                p["head_sha"],
                opened=p["number"] not in known,
                source=POLLER,
                from_fork=bool(p.get("from_fork")),
            )
            for p in fresh
        ]
        await _queue(store, candidates, report)
        if fresh:
            prs_after = max(p["updated_at"] for p in fresh)

    await set_cursor(store, CURSOR, {"runs_after": runs_after, "prs_after": prs_after})
    return report


async def _queue(store: Store, candidates: list[Any], report: PollReport) -> None:
    already = await seen(store, *(event.key for event in candidates))
    for event in candidates:
        if event.key in already:
            continue  # a webhook (or an earlier poll) queued it
        event_id, new = await enqueue(store, event)
        report.events.append(
            {"id": event_id, "type": event.type, "key": event.key, "new": new}
        )


def _tool_list(outcome: Any, field_name: str) -> list[dict[str, Any]]:
    if not outcome.ok:
        raise SessionError(
            str(outcome.error_code), str(outcome.data.get("message")), "see the server"
        )
    return list(outcome.data.get(field_name, []))


async def run(args: argparse.Namespace) -> int:
    try:
        env = load_env(args.env_file, {})
        settings = load_agent_settings(env)
        problems: list[str] = []
        store = Store(store_settings(env, problems), application="lm-ops-poller")
        workflows = tuple(
            w.strip()
            for w in env.get(
                "LM_OPS_EVENTS_WORKFLOWS", ",".join(DEFAULT_WORKFLOWS)
            ).split(",")
            if w.strip()
        )
        problems.extend(
            f"LM_OPS_EVENTS_WORKFLOWS: {w} isn't a workflow file path"
            for w in workflows
            if not _WORKFLOW.match(w)
        )
        raise_problems(problems)
        key = read_key_file(settings.key_file)
    except (ConfigError, ValueError, OSError) as err:
        print(err, file=sys.stderr)
        return 2
    cid = args.correlation_id or correlation_id(settings.identity, "poll")

    async def list_runs() -> list[dict[str, Any]]:
        async with McpSession(
            settings.cicd_url, key, identity=settings.identity, correlation_id=cid
        ) as cicd:
            return _tool_list(
                await cicd.call(
                    "list_workflow_runs", {"status": "completed", "limit": LIMIT}
                ),
                "runs",
            )

    async def list_prs() -> list[dict[str, Any]]:
        async with McpSession(
            settings.git_url, key, identity=settings.identity, correlation_id=cid
        ) as git:
            return _tool_list(
                await git.call("list_pull_requests", {"state": "open", "limit": LIMIT}),
                "pull_requests",
            )

    try:
        report = await poll(
            store,
            list_runs=list_runs,
            list_prs=list_prs,
            workflows=workflows,
            default_branch=env.get("LM_OPS_DEFAULT_BRANCH", "master"),
            cid=cid,
        )
    except StoreError as err:
        print(f"Ops store: {err}", file=sys.stderr)
        return 1
    print(
        json.dumps(asdict(report) | {"summary": report.summary()})
        if args.json
        else report.summary()
    )
    return 1 if report.errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.events.poller", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--env-file", type=Path, help="KEY=VALUE settings file")
    parser.add_argument("--correlation-id", help="the poll event's correlation ID")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
