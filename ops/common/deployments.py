"""Deployments in the ops store (schema 3): history, the deploy lock, desired state.

At most one row is 'running' (a partial unique index), so taking the lock and
recording the deployment are one insert. The newest 'succeeded' row is what
staging should run. A row left 'running' by a server that stopped is marked
failed ('interrupted') the next time the server starts deploying.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ops.common.store import Store

STATUSES = ("running", "succeeded", "reverted", "failed")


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
) -> int | None:
    """The new deployment's ID, or None if another is running (the lock is taken)."""
    async with store.transaction() as cur:
        await cur.execute(
            "INSERT INTO deployments (kind, sha, previous_sha, status, requested_by,"
            " correlation_id, approval_run_id)"
            " VALUES (%s, %s, %s, 'running', %s, %s, %s)"
            " ON CONFLICT ((true)) WHERE status = 'running' DO NOTHING RETURNING id",
            (kind, sha, previous_sha, requested_by, correlation_id, approval_run_id),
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
    """The newest successful deployment: what staging should be running."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM deployments WHERE status = 'succeeded'"
            " ORDER BY created_at DESC, id DESC LIMIT 1"
        )
        row = await cur.fetchone()
    return None if row is None else _row(row)


async def succeeded_shas(store: Store, limit: int = 50) -> list[str]:
    """Commits that deployed successfully, newest first: what a rollback may target."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT sha FROM deployments WHERE status = 'succeeded'"
            " ORDER BY created_at DESC, id DESC LIMIT %s",
            (limit,),
        )
        rows = await cur.fetchall()
    seen: list[str] = []
    for row in rows:
        if row["sha"] not in seen:
            seen.append(row["sha"])
    return seen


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
    """Marks deployments left running by a server that stopped; returns their IDs."""
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE deployments SET status = 'failed', finished_at = now(),"
            " error = 'interrupted: the containers server stopped during the deployment;"
            " check get_service_status' WHERE status = 'running' RETURNING id"
        )
        rows = await cur.fetchall()
    return [int(row["id"]) for row in rows]
