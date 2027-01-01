"""Deployments in the ops store (schema 3): history, the deploy lock, desired state.

At most one row is 'running' (a partial unique index), so taking the lock and
recording the deployment are one insert. The newest 'succeeded' row is what
staging should run. A row left 'running' by a server that stopped is marked
failed ('interrupted') the next time the server starts deploying.

Restarts (item 13a, schema 5) are rows of kind 'restart': they take the same
lock, and their commit is the one already deployed, so they never change
what staging should run (D67).

Platform applies (item 15a) are rows of kind 'apply', for the same reason: a
Terraform apply can replace staging's database, so it must not run during a
deploy, nor a deploy during it (D90). Their commit is the configuration's.
The iac server runs them, so only it may call one interrupted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ops.common.store import Store

STATUSES = ("running", "succeeded", "reverted", "failed")
APPLY = "apply"  # a platform apply (item 15a)


@dataclass
class Deployment:
    id: int
    kind: str
    sha: str
    previous_sha: str | None
    status: str
    requested_by: str
    correlation_id: str | None
    approval_run_id: int | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None
    steps: list[dict[str, Any]] = field(default_factory=list)
    incident: int | None = None
    service: str | None = None


def _row(row: dict[str, Any]) -> Deployment:
    steps = row["steps"]
    if isinstance(steps, str):
        steps = json.loads(steps)
    return Deployment(
        id=row["id"],
        kind=row["kind"],
        sha=row["sha"],
        previous_sha=row["previous_sha"],
        status=row["status"],
        requested_by=row["requested_by"],
        correlation_id=row["correlation_id"],
        approval_run_id=row["approval_run_id"],
        error=row["error"],
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        steps=list(steps or []),
        incident=row.get("incident"),
        service=row.get("service"),
    )


async def start(
    store: Store,
    *,
    kind: str,
    sha: str,
    previous_sha: str | None,
    requested_by: str,
    correlation_id: str | None,
    approval_run_id: int | None,
    incident: int | None = None,
    service: str | None = None,
) -> int | None:
    """The new deployment's ID, or None if another is running (the lock is taken)."""
    async with store.transaction() as cur:
        await cur.execute(
            "INSERT INTO deployments (kind, sha, previous_sha, status, requested_by,"
            " correlation_id, approval_run_id, incident, service)"
            " VALUES (%s, %s, %s, 'running', %s, %s, %s, %s, %s)"
            " ON CONFLICT ((true)) WHERE status = 'running' DO NOTHING RETURNING id",
            (
                kind,
                sha,
                previous_sha,
                requested_by,
                correlation_id,
                approval_run_id,
                incident,
                service,
            ),
        )
        row = await cur.fetchone()
    return None if row is None else int(row["id"])


async def save_steps(
    store: Store, deployment_id: int, steps: list[dict[str, Any]]
) -> None:
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE deployments SET steps = %s::jsonb WHERE id = %s",
            (json.dumps(steps), deployment_id),
        )


async def finish(
    store: Store, deployment_id: int, status: str, error: str | None
) -> None:
    assert status in STATUSES[1:]
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE deployments SET status = %s, error = %s, finished_at = now()"
            " WHERE id = %s AND status = 'running'",
            (status, error, deployment_id),
        )


async def get(store: Store, deployment_id: int) -> Deployment | None:
    async with store.transaction() as cur:
        await cur.execute("SELECT * FROM deployments WHERE id = %s", (deployment_id,))
        row = await cur.fetchone()
    return None if row is None else _row(row)


async def running(store: Store) -> Deployment | None:
    async with store.transaction() as cur:
        await cur.execute("SELECT * FROM deployments WHERE status = 'running'")
        row = await cur.fetchone()
    return None if row is None else _row(row)


async def current(store: Store) -> Deployment | None:
    """The newest successful deploy or rollback: what staging should be running."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM deployments WHERE status = 'succeeded'"
            " AND kind IN ('deploy', 'rollback') ORDER BY created_at DESC, id DESC LIMIT 1"
        )
        row = await cur.fetchone()
    return None if row is None else _row(row)


async def latest_success(store: Store, sha: str) -> Deployment | None:
    """The newest deploy or rollback of this commit that succeeded (item 14a: release tags)."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM deployments WHERE sha = %s AND status = 'succeeded'"
            " AND kind IN ('deploy', 'rollback') ORDER BY created_at DESC, id DESC LIMIT 1",
            (sha,),
        )
        row = await cur.fetchone()
    return None if row is None else _row(row)


async def succeeded_shas(store: Store, limit: int = 50) -> list[str]:
    """Commits that deployed successfully, newest first: what a rollback may target."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT sha FROM deployments WHERE status = 'succeeded'"
            " AND kind IN ('deploy', 'rollback') ORDER BY created_at DESC, id DESC LIMIT %s",
            (limit,),
        )
        rows = await cur.fetchall()
    seen: list[str] = []
    for row in rows:
        if row["sha"] not in seen:
            seen.append(row["sha"])
    return seen


async def rollback_target(store: Store) -> tuple[str | None, str | None]:
    """(current commit, the last good one before it). The last good one is the
    newest commit that deployed successfully, other than the current one, and
    that no rollback has gone back from (a commit rolled back from was bad)."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT kind, sha, previous_sha FROM deployments WHERE status = 'succeeded'"
            " AND kind IN ('deploy', 'rollback') ORDER BY created_at DESC, id DESC LIMIT 50"
        )
        rows = await cur.fetchall()
    if not rows:
        return None, None
    current = rows[0]["sha"]
    bad = {r["previous_sha"] for r in rows if r["kind"] == "rollback"}
    for row in rows:
        if row["sha"] != current and row["sha"] not in bad:
            return current, row["sha"]
    return current, None


async def restarts(store: Store, *, incident: int, service: str) -> int:
    """Restarts of `service` that ran during `incident`, whatever their result."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT count(*) AS n FROM deployments WHERE kind = 'restart'"
            " AND incident = %s AND service = %s AND status <> 'running'",
            (incident, service),
        )
        row = await cur.fetchone()
    return int(row["n"]) if row else 0


async def recent(store: Store, limit: int = 10) -> list[Deployment]:
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM deployments ORDER BY created_at DESC, id DESC LIMIT %s",
            (limit,),
        )
        rows = await cur.fetchall()
    return [_row(row) for row in rows]


async def since(store: Store, days: int) -> list[Deployment]:
    """Deployments started in the last `days` days, oldest first (the metrics exporter)."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM deployments"
            " WHERE created_at >= now() - make_interval(days => %s)"
            " ORDER BY created_at, id",
            (days,),
        )
        rows = await cur.fetchall()
    return [_row(row) for row in rows]


async def interrupt(store: Store) -> list[int]:
    """Marks deployments left running by a server that stopped; returns their IDs.

    The containers server's own rows only: an apply that is running belongs to
    the iac server, which may well be alive (interrupt_apply)."""
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE deployments SET status = 'failed', finished_at = now(),"
            " error = 'interrupted: the containers server stopped during the deployment;"
            " check get_service_status' WHERE status = 'running'"
            " AND kind <> 'apply' RETURNING id"
        )
        rows = await cur.fetchall()
    return [int(row["id"]) for row in rows]


async def interrupt_apply(store: Store) -> list[int]:
    """The same for applies, called by the iac server when it starts (item 15a)."""
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE deployments SET status = 'failed', finished_at = now(),"
            " error = 'interrupted: the iac server stopped during the apply;"
            " check_drift shows what is left to do' WHERE status = 'running'"
            " AND kind = 'apply' RETURNING id"
        )
        rows = await cur.fetchall()
    return [int(row["id"]) for row in rows]
