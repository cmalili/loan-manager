"""Saved Terraform plans in the ops store (schema 8, item 15a).

The iac server saves a plan to a file and records it here. The cicd server
reads the record to show Christopher what he is asked to approve, and to work
out the approval's fingerprint: the first 40 hex characters of the plan file's
SHA-256. The iac server hashes the file again before it applies it, so neither
this record nor the file can change after the approval (D88).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ops.common.errors import ErrorCode, OpsError
from ops.common.store import Store

TARGET = re.compile(r"^platform:([1-9]\d{0,8})$")
# A plan's status comes from its apply, if it has one (deployments.STATUSES).
_FROM_APPLY = {"running": "applying", "succeeded": "applied", "failed": "failed"}


@dataclass(frozen=True)
class Plan:
    id: int
    sha256: str
    content: str
    commit_sha: str
    details: dict[str, Any]  # summary, counts, changes, effects, blockers
    requested_by: str
    created_at: datetime
    deployment_id: int | None
    apply_status: str | None  # the apply's row, when there is one

    @property
    def fingerprint(self) -> str:
        return self.sha256[:40]

    @property
    def target(self) -> str:
        return f"platform:{self.id}"

    @property
    def status(self) -> str:
        """planned, applying, applied or failed."""
        if self.deployment_id is None:
            return "planned"
        return _FROM_APPLY.get(self.apply_status or "", "failed")

    def problem(self, hours: int, now: datetime | None = None) -> str | None:
        """Why this plan can't be approved or applied any more, or None."""
        if self.status != "planned":
            return f"plan {self.id} was already used ({self.status})"
        if blockers := self.details.get("blockers"):
            return f"plan {self.id} is blocked: " + "; ".join(blockers)
        now = now or datetime.now(timezone.utc)
        if now - self.created_at >= timedelta(hours=hours):
            return f"plan {self.id} is older than {hours} hours"
        return None


def _plan(row: dict[str, Any]) -> Plan:
    details = row["details"]
    return Plan(
        id=int(row["id"]),
        sha256=row["sha256"],
        content=row["content"],
        commit_sha=row["commit_sha"],
        details=json.loads(details) if isinstance(details, str) else details,
        requested_by=row["requested_by"],
        created_at=row["created_at"],
        deployment_id=row["deployment_id"],
        apply_status=row["apply_status"],
    )


async def save(
    store: Store,
    *,
    sha256: str,
    content: str,
    commit_sha: str,
    details: dict[str, Any],
    requested_by: str,
    correlation_id: str | None,
) -> int:
    async with store.transaction() as cur:
        await cur.execute(
            "INSERT INTO platform_plans (sha256, content, commit_sha, details,"
            " requested_by, correlation_id) VALUES (%s, %s, %s, %s::jsonb, %s, %s)"
            " RETURNING id",
            (
                sha256,
                content,
                commit_sha,
                json.dumps(details),
                requested_by,
                correlation_id,
            ),
        )
        row = await cur.fetchone()
    assert row is not None
    return int(row["id"])


async def get(store: Store, plan_id: int) -> Plan | None:
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT p.*, d.status AS apply_status FROM platform_plans p"
            " LEFT JOIN deployments d ON d.id = p.deployment_id WHERE p.id = %s",
            (plan_id,),
        )
        row = await cur.fetchone()
    return None if row is None else _plan(row)


async def latest(store: Store) -> Plan | None:
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT p.*, d.status AS apply_status FROM platform_plans p"
            " LEFT JOIN deployments d ON d.id = p.deployment_id"
            " ORDER BY p.id DESC LIMIT 1"
        )
        row = await cur.fetchone()
    return None if row is None else _plan(row)


@dataclass(frozen=True)
class Earlier:
    """An earlier plan for the very same change, and what was asked about it."""

    plan: Plan
    request_id: str | None
    requested_by: str | None


async def same_change(store: Store, content: str, *, days: int = 30) -> Earlier | None:
    """The newest plan with this content that Christopher was asked about, or
    that was applied (item 15b). The agents use it so they don't ask twice."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT p.*, d.status AS apply_status, r.request_id, r.requested_by AS asked_by"
            " FROM platform_plans p"
            " LEFT JOIN deployments d ON d.id = p.deployment_id"
            " LEFT JOIN LATERAL (SELECT request_id, requested_by FROM approval_requests"
            "   WHERE action = 'apply' AND target = 'platform:' || p.id"
            "   ORDER BY created_at DESC LIMIT 1) r ON true"
            " WHERE p.content = %s AND p.created_at > now() - make_interval(days => %s)"
            " AND (r.request_id IS NOT NULL OR p.deployment_id IS NOT NULL)"
            " ORDER BY p.id DESC LIMIT 1",
            (content, days),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    return Earlier(_plan(row), row["request_id"], row["asked_by"])


async def link(store: Store, plan_id: int, deployment_id: int) -> bool:
    """Ties the plan to its apply; False if another apply already took it."""
    async with store.transaction() as cur:
        await cur.execute(
            "UPDATE platform_plans SET deployment_id = %s"
            " WHERE id = %s AND deployment_id IS NULL RETURNING id",
            (deployment_id, plan_id),
        )
        return await cur.fetchone() is not None


async def by_target(store: Store, target: str) -> Plan:
    """The plan an approval request names (platform:<number>)."""
    match = TARGET.match(target)
    if not match:
        raise OpsError(
            ErrorCode.INVALID_INPUT,
            "For apply, target is platform:<plan number>, from plan_changes on the "
            "iac server.",
        )
    plan = await get(store, int(match[1]))
    if plan is None:
        raise OpsError(
            ErrorCode.NOT_FOUND,
            f"No platform plan {match[1]}.",
            remediation="plan_changes on the iac server makes one.",
        )
    return plan
