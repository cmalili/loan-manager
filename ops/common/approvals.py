"""Approvals bound to fingerprints (item 8, design section 7).

An approval is a run of `.github/workflows/approval.yml` waiting on the
`staging-approval` environment, where Christopher is the only required
reviewer. The server that does the work checks the approval itself, through
GitHub, every time; it never takes an agent's or another server's word:

1. The run is the approval workflow, started by the server's own GitHub App
   (`<app>[bot]`), from the default branch, by workflow_dispatch.
2. Its title names the same action, target and fingerprint as the call. The
   server works out the fingerprint itself from GitHub's current state (a
   PR's head commit, a branch's head commit, a run and its attempt), so a new
   commit makes an old approval useless.
3. An approver from the policy approved it in the policy's environment, and
   nobody rejected it.
4. It was requested less than `approvals.expire_hours` (24) ago.
5. It hasn't been used: each approval allows one call (the ops store keeps
   the uses).

Lesson: Approval Workflows and Human-AI Collaboration (approval gates,
human-first and AI-first patterns, audit of who approved what).
"""

from __future__ import annotations

import hashlib
import re
import secrets
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from ops.common.errors import ErrorCode, OpsError
from ops.common.policy import ApprovalSettings
from ops.common.store import Store, StoreError

WORKFLOW = ".github/workflows/approval.yml"
WORKFLOW_FILE = "approval.yml"

# What each action's fingerprint is. Item 18 adds restore (the backup ID).
# .github/workflows/approval.yml lists the same actions (a test compares them).
ACTIONS: dict[str, str] = {
    "merge": "the pull request's head commit",
    "trigger_pipeline": "the branch's head commit",
    "rerun_failed_jobs": "the run and its attempt",
    "cancel_pipeline": "the run and its attempt",
    # Item 10: staging deploys and rollbacks; the target is commit:<sha>.
    "deploy": "the commit deployed to staging",
    "rollback": "the commit staging goes back to",
    # Item 14a: deleting branches; the target is branches:<how many>.
    "cleanup": "the exact list of branches and the commit each points at",
    # Item 15a: a Terraform apply; the target is platform:<plan number>.
    "apply": "the saved Terraform plan",
}
MAX_CLEANUP = 50  # branches in one cleanup


def branch_list_fingerprint(branches: dict[str, str]) -> str:
    """A cleanup's fingerprint: the exact branches and their commits (D80).

    40 hex characters, like a commit's, from a SHA-256 over `name@sha` lines
    in name order. A branch that moves, or one more or one fewer, changes it.
    """
    lines = "\n".join(f"{name}@{sha}" for name, sha in sorted(branches.items()))
    return hashlib.sha256(lines.encode()).hexdigest()[:40]


_REQUEST_ID = re.compile(r"^apr-[0-9a-f]{12}$")
_TITLE = re.compile(
    r"^Approval (?P<id>apr-[0-9a-f]{12}): (?P<action>[a-z_]+) "
    r"(?P<target>\S{1,120}) @ (?P<fingerprint>[0-9a-f]{40}|\d{1,20}:\d{1,4})$"
)


@dataclass(frozen=True)
class Subject:
    """What an approval is for."""

    action: str
    target: str  # pr:11, master, run:123, commit:<sha>
    fingerprint: str  # worked out by the server, never given by the caller


# The approval a call used, set by ApprovalGate.consume for the rest of that
# call: a tool that may need an approval itself (a risky deploy) sees that the
# call already has one, instead of asking for a second.
APPROVED: ContextVar[tuple[Subject, int] | None] = ContextVar("approved", default=None)
_CHECKED: ContextVar[tuple[Subject, int] | None] = ContextVar("checked", default=None)


def approved_run(subject: Subject) -> int | None:
    """The approval run this call already used for `subject`, if any."""
    found = APPROVED.get()
    return found[1] if found is not None and found[0] == subject else None


def new_request_id() -> str:
    return f"apr-{secrets.token_hex(6)}"


def valid_request_id(value: str) -> bool:
    return bool(_REQUEST_ID.match(value))


def title(request_id: str, subject: Subject) -> str:
    return f"Approval {request_id}: {subject.action} {subject.target} @ {subject.fingerprint}"


def parse_title(text: str) -> tuple[str, Subject] | None:
    match = _TITLE.match(text or "")
    if not match:
        return None
    return match["id"], Subject(match["action"], match["target"], match["fingerprint"])


@dataclass(frozen=True)
class Verdict:
    status: str  # approved, rejected, pending, expired, invalid, used
    detail: str
    run_id: int | None = None
    url: str | None = None
    approver: str | None = None
    requested_at: str | None = None
    expires_at: str | None = None

    @property
    def approved(self) -> bool:
        return self.status == "approved"


class GitHubReader(Protocol):
    async def get_json(self, path: str, params: Any = None) -> Any: ...


def _when(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


class ApprovalVerifier:
    def __init__(
        self,
        github: GitHubReader,
        *,
        repo: str,
        app_slug: str,
        default_branch: str,
        settings: ApprovalSettings,
        now: Any = None,
    ) -> None:
        self.github = github
        self.repo = repo
        self.bot = f"{app_slug}[bot]"
        self.default_branch = default_branch
        self.settings = settings
        self._now = now or (lambda: datetime.now(timezone.utc))

    async def verify(self, run_id: int, subject: Subject) -> Verdict:
        run = await self.github.get_json(f"/repos/{self.repo}/actions/runs/{run_id}")
        url = run.get("html_url")
        created = _when(run.get("created_at"))
        expires = (
            created + timedelta(hours=self.settings.expire_hours) if created else None
        )

        def verdict(status: str, detail: str, approver: str | None = None) -> Verdict:
            return Verdict(
                status,
                detail,
                run_id,
                url,
                approver,
                created.isoformat() if created else None,
                expires.isoformat() if expires else None,
            )

        problems = []
        if str(run.get("path", "")).split("@")[0] != WORKFLOW:
            problems.append(f"it isn't a run of {WORKFLOW}")
        if run.get("event") != "workflow_dispatch":
            problems.append("it wasn't started by workflow_dispatch")
        if run.get("head_branch") != self.default_branch:
            problems.append(f"it didn't run from {self.default_branch}")
        if (run.get("actor") or {}).get("login") != self.bot:
            problems.append(f"{self.bot} didn't start it")
        parsed = parse_title(run.get("display_title", ""))
        if parsed is None or parsed[1] != subject:
            problems.append(
                f"it approves something else ({run.get('display_title', '')[:120]!r}), "
                f"not {subject.action} {subject.target} @ {subject.fingerprint}"
            )
        if problems:
            return verdict(
                "invalid", "Not a valid approval: " + "; ".join(problems) + "."
            )
        if expires is None or self._now() >= expires:
            return verdict(
                "expired",
                f"The request is older than {self.settings.expire_hours} hours.",
            )

        reviews = await self.github.get_json(
            f"/repos/{self.repo}/actions/runs/{run_id}/approvals"
        )
        environment = self.settings.environment
        for review in reviews or []:
            names = {e.get("name") for e in review.get("environments") or []}
            login = (review.get("user") or {}).get("login")
            if environment not in names:
                continue
            if review.get("state") == "rejected":
                return verdict("rejected", f"{login} rejected it.", login)
        for review in reviews or []:
            names = {e.get("name") for e in review.get("environments") or []}
            login = (review.get("user") or {}).get("login")
            if (
                review.get("state") == "approved"
                and environment in names
                and login in self.settings.approvers
            ):
                return verdict(
                    "approved", f"{login} approved it in {environment}.", login
                )
        if run.get("status") in (
            "waiting",
            "queued",
            "requested",
            "pending",
            "in_progress",
        ):
            return verdict(
                "pending",
                f"Waiting for {', '.join(self.settings.approvers) or 'an approver'} in GitHub.",
            )
        return verdict(
            "invalid",
            f"The run ended ({run.get('conclusion')}) without an approval from "
            f"{', '.join(self.settings.approvers) or 'an approver'}.",
        )


# ---- requests and uses, in the ops store -----------------------------------------


@dataclass(frozen=True)
class Request:
    request_id: str
    subject: Subject
    run_id: int | None
    url: str | None
    requested_by: str
    risk_score: int | None
    created_at: datetime
    branches: tuple[str, ...] | None = None  # a cleanup's names (item 14b)


def _request(row: dict[str, Any]) -> Request:
    names = row.get("branches")
    return Request(
        row["request_id"],
        Subject(row["action"], row["target"], row["fingerprint"]),
        row["run_id"],
        row["url"],
        row["requested_by"],
        row["risk_score"],
        row["created_at"],
        tuple(names) if names is not None else None,
    )


async def save_request(
    store: Store,
    request_id: str,
    subject: Subject,
    *,
    run_id: int | None,
    url: str | None,
    requested_by: str,
    correlation_id: str | None,
    risk_score: int | None,
    branches: list[str] | None = None,
) -> None:
    async with store.transaction() as cur:
        await cur.execute(
            "INSERT INTO approval_requests (request_id, action, target, fingerprint, run_id,"
            " url, requested_by, correlation_id, risk_score, branches)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                request_id,
                subject.action,
                subject.target,
                subject.fingerprint,
                run_id,
                url,
                requested_by,
                correlation_id,
                risk_score,
                branches,
            ),
        )


async def get_request(store: Store, request_id: str) -> Request | None:
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM approval_requests WHERE request_id = %s", (request_id,)
        )
        row = await cur.fetchone()
    return _request(row) if row else None


async def latest_request(store: Store, subject: Subject, hours: int) -> Request | None:
    """The newest request for this action and fingerprint within its lifetime."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM approval_requests WHERE action = %s AND target = %s"
            " AND fingerprint = %s AND created_at > now() - make_interval(hours => %s)"
            " ORDER BY created_at DESC LIMIT 1",
            (subject.action, subject.target, subject.fingerprint, hours),
        )
        row = await cur.fetchone()
    return _request(row) if row else None


async def superseded_requests(
    store: Store, subject: Subject, *, days: int = 7, limit: int = 5
) -> list[Request]:
    """Recent requests for the same action and target at another fingerprint.

    Every plan has its own number, so for an apply any other plan counts: only
    the newest plan is worth a decision."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM approval_requests WHERE action = %s"
            " AND (target = %s OR action = 'apply')"
            " AND fingerprint <> %s AND run_id IS NOT NULL"
            " AND created_at > now() - make_interval(days => %s)"
            " ORDER BY created_at DESC LIMIT %s",
            (subject.action, subject.target, subject.fingerprint, days, limit),
        )
        rows = await cur.fetchall()
    return [_request(row) for row in rows]


async def recent_requests(
    store: Store, *, hours: int, limit: int = 20
) -> list[Request]:
    """Requests made in the last `hours`, newest first (item 12b: the
    monitoring agent's pushes and reminders)."""
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT * FROM approval_requests"
            " WHERE created_at > now() - make_interval(hours => %s)"
            " ORDER BY created_at DESC LIMIT %s",
            (hours, limit),
        )
        rows = await cur.fetchall()
    return [_request(row) for row in rows]


async def used(store: Store, run_id: int) -> dict[str, Any] | None:
    async with store.transaction() as cur:
        await cur.execute("SELECT * FROM approval_uses WHERE run_id = %s", (run_id,))
        return await cur.fetchone()


async def consume(
    store: Store, run_id: int, *, identity: str, tool: str, correlation_id: str | None
) -> bool:
    """Mark the approval used; False if someone used it first."""
    async with store.transaction() as cur:
        await cur.execute(
            "INSERT INTO approval_uses (run_id, identity, tool, correlation_id)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (run_id) DO NOTHING RETURNING run_id",
            (run_id, identity, tool, correlation_id),
        )
        return await cur.fetchone() is not None


# ---- the gate in front of calls that need an approval ---------------------------

SubjectFor = Any  # async (tool, arguments) -> Subject; raises OpsError for bad input


class ApprovalGate:
    """For grants marked `approval: required` (ops/policy.yaml).

    check() finds the newest request for the call's exact subject and verifies
    it with GitHub; consume() marks it used once the write guard has let the
    call through, so a refused or frozen call doesn't use up an approval.
    """

    def __init__(
        self,
        *,
        store: Store | None,
        verifier: Any,  # () -> ApprovalVerifier, with the current policy's settings
        subject_for: SubjectFor,
        hours: Any,  # () -> int
    ) -> None:
        self._store = store
        self._verifier = verifier
        self._subject_for = subject_for
        self._hours = hours

    async def check(
        self, identity: str | None, tool: str, arguments: dict[str, Any]
    ) -> tuple[OpsError | None, int | None]:
        """(None, run_id) when an unused approval covers the call, else (OpsError, None)."""

        def required(message: str, **context: Any) -> tuple[OpsError, None]:
            return OpsError(ErrorCode.APPROVAL_REQUIRED, message, context=context), None

        if self._store is None or self._store.setup_problem():
            return required(
                f"{tool} needs an approval, and the ops store isn't set up."
            )
        try:
            subject = await self._subject_for(tool, arguments)
        except OpsError as err:
            return err, None
        about = {
            "action": subject.action,
            "target": subject.target,
            "fingerprint": subject.fingerprint,
        }
        try:
            await self._store.require_schema()
            request = await latest_request(self._store, subject, self._hours())
            if request is None or request.run_id is None:
                return required(
                    f"{tool} on {subject.target} needs Christopher's approval for "
                    f"{subject.fingerprint[:12]}, and none was requested.",
                    **about,
                )
            verdict = await self._verifier().verify(request.run_id, subject)
            if not verdict.approved:
                return required(
                    f"Approval {request.request_id} for {tool} on {subject.target} is "
                    f"{verdict.status}: {verdict.detail}",
                    request_id=request.request_id,
                    url=verdict.url,
                    **about,
                )
            if await used(self._store, request.run_id):
                return required(
                    f"Approval {request.request_id} was already used; each approval "
                    "allows one call.",
                    request_id=request.request_id,
                    **about,
                )
        except StoreError as err:
            return required(
                f"{tool} needs an approval, and the ops store failed: {err}"
            )
        except OpsError as err:  # GitHub couldn't confirm it: fail closed
            return err, None
        _CHECKED.set((subject, request.run_id))
        return None, request.run_id

    async def consume(
        self, run_id: int, identity: str | None, tool: str, correlation_id: str | None
    ) -> OpsError | None:
        assert self._store is not None
        try:
            fresh = await consume(
                self._store,
                run_id,
                identity=identity or "unknown",
                tool=tool,
                correlation_id=correlation_id,
            )
        except StoreError as err:
            return OpsError(
                ErrorCode.APPROVAL_REQUIRED,
                f"Couldn't record the approval's use: {err}",
            )
        if not fresh:
            return OpsError(
                ErrorCode.APPROVAL_REQUIRED,
                "That approval was used by another call a moment ago; each approval allows one call.",
            )
        checked = _CHECKED.get()
        if checked is not None and checked[1] == run_id:
            APPROVED.set(checked)
        return None
