"""The event queue in the ops store (design section 8).

- Duplicates are dropped: an event whose key was seen in the last 10 minutes
  only adds to that event's `duplicates` count.
- Priority: lower numbers first, then oldest first.
- Failed handling is retried twice (after 1 and 5 minutes), then parked for
  Christopher (`python -m ops.events log --status parked`, then `requeue`).
- An event whose server is down isn't given up: it's held, without counting
  the attempt, for up to a day (`hold`, item 16a).
- Claiming uses FOR UPDATE SKIP LOCKED, so two dispatchers never take the same
  event.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ops.common.store import Store
from ops.events.model import TYPES, NewEvent

DEDUPE_MINUTES = 10
MAX_ATTEMPTS = 3  # the first try and two retries
BACKOFF_S = (60, 300)
HOLD_HOURS = 24
OUTCOME_CHARS = 500


class PublishRefused(Exception):
    """A source tried to publish an event type it may not publish."""


@dataclass(frozen=True)
class Event:
    id: int
    type: str
    key: str
    priority: int
    source: str
    payload: dict[str, Any]
    correlation_id: str
    status: str
    attempts: int
    duplicates: int
    received_at: datetime
    available_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    handler: str | None
    outcome: str | None


def _event(row: dict[str, Any]) -> Event:
    return Event(**row)


async def enqueue(store: Store, event: NewEvent) -> tuple[int, bool]:
    """(event id, True) for a new event; (existing id, False) for a duplicate."""
    kind = TYPES.get(event.type)
    if kind is None:
        raise PublishRefused(f"unknown event type {event.type!r}")
    if event.source not in kind.sources:
        raise PublishRefused(f"{event.source} may not publish {event.type}")
    async with store.transaction() as cur:
        # One insert per key at a time, so two sources can't both add it.
        await cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (event.key,))
        await cur.execute(
            "SELECT id FROM events WHERE key = %s"
            " AND received_at > now() - make_interval(mins => %s)"
            " ORDER BY id DESC LIMIT 1",
            (event.key, DEDUPE_MINUTES),
        )
        row = await cur.fetchone()
        if row:
            await cur.execute(
                "UPDATE events SET duplicates = duplicates + 1 WHERE id = %s",
                (row["id"],),
            )
            return int(row["id"]), False
        await cur.execute(
            "INSERT INTO events (type, key, priority, source, payload, correlation_id, handler)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (
                event.type,
                event.key,
                kind.priority,
                event.source,
                json.dumps(event.payload),
                event.correlation_id(),
                kind.handler,
            ),
        )
        row = await cur.fetchone()
        assert row is not None
        return int(row["id"]), True


async def seen(store: Store, *keys: str) -> set[str]:
    """Which of these keys any event ever had (the poller's memory)."""
    if not keys:
        return set()
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT DISTINCT key FROM events WHERE key = ANY(%s)", (list(keys),)
        )
        return {row["key"] for row in await cur.fetchall()}


async def known_prs(store: Store, *numbers: int) -> set[int]:
    """Pull requests that already had an event (later commits are updates)."""
    found = set()
    async with store.transaction() as cur:
        for number in numbers:
            await cur.execute(
                "SELECT 1 FROM events WHERE key LIKE %s LIMIT 1", (f"pr:{number}:%",)
            )
            if await cur.fetchone():
                found.add(number)
    return found


async def claim(store: Store, *, types: list[str] | None = None) -> Event | None:
    """The next event to handle (it becomes `running`), or None."""
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE events SET status = 'running', attempts = attempts + 1,"
            " started_at = now(), finished_at = NULL"
            " WHERE id = (SELECT id FROM events"
            "   WHERE status = 'queued' AND available_at <= now()"
            "   AND (%(types)s::text[] IS NULL OR type = ANY(%(types)s::text[]))"
            "   ORDER BY priority, received_at, id LIMIT 1 FOR UPDATE SKIP LOCKED)"
            " RETURNING *",
            {"types": types},
        )
        row = await cur.fetchone()
    return _event(row) if row else None


async def finish(store: Store, event_id: int, status: str, outcome: str) -> None:
    """Handled (`done`) or not for anyone (`skipped`)."""
    assert status in ("done", "skipped")
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE events SET status = %s, outcome = %s, finished_at = now() WHERE id = %s",
            (status, outcome[:OUTCOME_CHARS], event_id),
        )


async def fail(store: Store, event_id: int, outcome: str) -> str:
    """Retry later, or park after the last attempt; returns the new status."""
    async with store.transaction() as cur:
        await cur.execute("SELECT attempts FROM events WHERE id = %s", (event_id,))
        row = await cur.fetchone()
        attempts = int(row["attempts"]) if row else MAX_ATTEMPTS
        if attempts >= MAX_ATTEMPTS:
            await cur.execute(
                "UPDATE events SET status = 'parked', outcome = %s, finished_at = now()"
                " WHERE id = %s",
                (outcome[:OUTCOME_CHARS], event_id),
            )
            return "parked"
        delay = BACKOFF_S[min(attempts, len(BACKOFF_S)) - 1]
        await cur.execute(
            "UPDATE events SET status = 'queued', outcome = %s,"
            " available_at = now() + make_interval(secs => %s) WHERE id = %s",
            (outcome[:OUTCOME_CHARS], delay, event_id),
        )
        return "queued"


async def release(store: Store, event_id: int, outcome: str) -> None:
    """Put a claimed event back without counting the attempt (freeze, shutdown)."""
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE events SET status = 'queued', attempts = greatest(attempts - 1, 0),"
            " outcome = %s WHERE id = %s",
            (outcome[:OUTCOME_CHARS], event_id),
        )


async def hold(store: Store, event_id: int, outcome: str) -> str:
    """A server the event needs is down: try again later without counting the
    attempt. The waits grow with the event's age (a quarter of it, from 30
    seconds to 2 minutes). After a day it's an ordinary failure, which ends in
    `parked`. Returns the new status."""
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE events SET status = 'queued', attempts = greatest(attempts - 1, 0),"
            " outcome = %s, available_at = now() + make_interval(secs => least(120,"
            " greatest(30, extract(epoch FROM now() - received_at)::float8 / 4)))"
            " WHERE id = %s AND received_at > now() - make_interval(hours => %s)"
            " RETURNING id",
            (outcome[:OUTCOME_CHARS], event_id, HOLD_HOURS),
        )
        if await cur.fetchone():
            return "queued"
    return await fail(store, event_id, outcome)


async def recover(store: Store) -> list[int]:
    """Events left `running` by a dispatcher that stopped: retry or park them."""
    async with store.transaction() as cur:
        await cur.execute("SELECT id FROM events WHERE status = 'running'")
        ids = [int(row["id"]) for row in await cur.fetchall()]
    for event_id in ids:
        await fail(store, event_id, "the dispatcher stopped while handling it")
    return ids


async def requested_rollback(store: Store, sha: str, *, hours: int) -> int | None:
    """The incident whose rollback request named this commit, newest first,
    within the last `hours` (item 13b, D77). Only the containers server may
    publish rollback_requested (enqueue checks the source), so the link is
    that server's own record, never an agent's word."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT payload FROM events WHERE type = 'rollback_requested'"
            " AND payload->>'sha' = %s"
            " AND received_at > now() - make_interval(hours => %s)"
            " ORDER BY received_at DESC LIMIT 1",
            (sha, hours),
        )
        row = await cur.fetchone()
    incident = (row["payload"] or {}).get("incident") if row else None
    return incident if isinstance(incident, int) and incident > 0 else None


async def requeue(store: Store, event_id: int) -> bool:
    """A parked event gets three more tries (Christopher's call)."""
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE events SET status = 'queued', attempts = 0, available_at = now(),"
            " outcome = 'requeued by hand' WHERE id = %s AND status = 'parked'",
            (event_id,),
        )
        return cur.rowcount == 1


# A finished poll that found nothing new: "checked 3 run(s) and 1 PR(s); queued 0
# event(s)". Polls with errors, or that queued something, don't end that way.
QUIET_POLL_ENDING = "; queued 0 event(s)"


async def recent(
    store: Store,
    *,
    limit: int = 20,
    status: str | None = None,
    hide_quiet_polls: bool = False,
) -> list[Event]:
    """Newest first. hide_quiet_polls leaves out polls that queued nothing,
    metric exports that worked (a failed one says "failed: ..."), monitoring
    and drift runs with nothing new, and platform runs with nothing to do."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM events"
            " WHERE (%(status)s::text IS NULL OR status = %(status)s::text)"
            " AND NOT (%(hide)s AND status = 'done' AND ("
            "(type = 'poll_github' AND right(coalesce(outcome, ''), %(n)s) = %(ending)s)"
            " OR (type = 'export_metrics' AND coalesce(outcome, '') NOT LIKE 'failed:%%')"
            " OR (type IN ('monitor_staging', 'check_drift')"
            " AND coalesce(outcome, '') LIKE 'nothing new%%')"
            " OR (type = 'plan_platform' AND coalesce(outcome, '') LIKE 'nothing to do%%')))"
            " ORDER BY id DESC LIMIT %(limit)s",
            {
                "status": status,
                "hide": hide_quiet_polls,
                "n": len(QUIET_POLL_ENDING),
                "ending": QUIET_POLL_ENDING,
                "limit": limit,
            },
        )
        return [_event(row) for row in await cur.fetchall()]


async def counts(store: Store) -> dict[str, int]:
    async with store.transaction() as cur:
        await cur.execute("SELECT status, count(*) AS n FROM events GROUP BY status")
        return {row["status"]: int(row["n"]) for row in await cur.fetchall()}


async def get_cursor(store: Store, name: str) -> dict[str, Any] | None:
    async with store.transaction() as cur:
        await cur.execute("SELECT value FROM cursors WHERE name = %s", (name,))
        row = await cur.fetchone()
    return dict(row["value"]) if row else None


async def set_cursor(store: Store, name: str, value: dict[str, Any]) -> None:
    async with store.transaction() as cur:
        await cur.execute(
            "INSERT INTO cursors (name, value, updated_at) VALUES (%s, %s, now())"
            " ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (name, json.dumps(value)),
        )
