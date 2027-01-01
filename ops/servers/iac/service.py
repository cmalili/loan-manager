"""What the `iac` server does (item 15a, docs/ops/iac-server.md).

- plan_changes: saves a plan of `platform`, and says what it would do.
- apply_changes: applies exactly that file, once, after Christopher approved
  its hash (D88). Backs the state up first, and checks the result with a
  second plan. It holds the deploy lock (D90).
- check_drift: compares `platform` and `governance` with what is really there,
  changing nothing. Governance can't be applied here at all (D9).
- get_state_summary: what Terraform manages, without any value.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ops.common import deployments, plans
from ops.common.errors import ErrorCode, OpsError
from ops.common.github import GitHubClient
from ops.common.policy import Policy
from ops.common.store import Store, StoreError
from ops.servers.iac.config import IacSettings
from ops.servers.iac.models import (
    ApplyStarted,
    ApplyStep,
    AttributeDiff,
    ConfigDrift,
    DriftItem,
    DriftReport,
    EarlierPlan,
    PlanCounts,
    PlannedChange,
    PlanStatus,
    PlatformPlan,
    StateResource,
    StateSummary,
)
from ops.servers.iac.terraform import (
    Change,
    PlanContents,
    Terraform,
    missing_imports,
)

logger = logging.getLogger(__name__)

# What a platform plan is made from: the configuration, and the files its
# containers mount (a hash of them is a label, D50).
WATCHED = ("infra/terraform/platform", "infra/monitoring")
ENVIRONMENT = "staging-approval"
RULESET = "master gate"
POLICY_VARIABLE = "master_deployment_policy_id"
TURN_WAIT_S = 60  # how long a plan waits for another Terraform run
STORE_RETRY_S = 300  # an apply may restart the ops store itself
NOTHING_LEFT = "a new plan has nothing left to change"
# Replacing these interrupts something people or agents notice.
EFFECTS = {
    "docker_container.ops_store": "The ops store restarts: for about a minute every "
    "agent's write is refused and events wait.",
    "docker_container.staging_db": "Staging's database restarts: staging is down for "
    "about a minute, which can raise a critical alert and open an incident.",
    "docker_container.prometheus": "Prometheus restarts: a short gap in the metrics, "
    "and alert timers start over.",
    "docker_container.grafana": "Grafana restarts: no dashboards for about a minute.",
}
_COMPLETE = re.compile(r"Apply complete! (Resources: [^\n.]+)")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def counted(counts: dict[str, int]) -> str:
    """Terraform's own wording, which Christopher knows from the terminal."""
    imported = f"{counts['import']} to import, " if counts["import"] else ""
    return (
        f"{imported}{counts['add']} to add, {counts['change']} to change, "
        f"{counts['destroy']} to destroy"
    )


def _diffs(change: Change) -> list[AttributeDiff]:
    return [
        AttributeDiff(name=a.name, before=a.before, after=a.after)
        for a in change.attributes
    ]


def effects(contents: PlanContents) -> list[str]:
    found = []
    for change in contents.changes:
        if not change.type == "docker_container":
            continue
        if change.action in ("replace", "destroy"):
            found.append(
                EFFECTS.get(
                    change.address,
                    f"{change.address} is "
                    f"{'replaced' if change.action == 'replace' else 'removed'}.",
                )
            )
        elif change.action == "update" and any(
            a.name == "must_run" for a in change.attributes
        ):
            found.append(f"{change.address} is stopped now; it starts again.")
    return found


@dataclass
class Compared:
    """What one comparison found."""

    items: list[DriftItem]
    content: str  # PlanContents.content_hash
    notes: list[str] = field(default_factory=list)
    earlier: EarlierPlan | None = None
    edited_at: str | None = None
    link: str | None = None


def drift_fingerprint(items: list[DriftItem], content: str) -> str | None:
    """16 hex characters over what differs, so "the same as last time" is exact.
    `content` is the plan's own hash, which covers values that aren't shown."""
    if not items:
        return None
    text = json.dumps([content, sorted([i.resource, i.what] for i in items)])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Checkout:
    """The configuration on this machine, against master."""

    commit: str
    dirty: list[str] = field(default_factory=list)
    on_master: bool | None = None  # None: GitHub didn't answer
    behind: list[str] = field(default_factory=list)  # watched files newer on master

    def blockers(self, branch: str) -> list[str]:
        found = []
        if self.dirty:
            found.append(f"uncommitted changes in {', '.join(self.dirty[:5])}")
        if self.on_master is None:
            found.append(f"GitHub didn't say whether {self.commit[:12]} is on {branch}")
        elif not self.on_master:
            found.append(f"{self.commit[:12]} isn't on {branch}")
        if self.behind:
            found.append(
                f"{branch} has newer platform files ({', '.join(self.behind[:5])}): "
                "git pull first"
            )
        return found


class IacService:
    def __init__(
        self,
        settings: IacSettings,
        *,
        github: GitHubClient,
        store: Store | None,
        policy: Callable[[], Policy],
        platform: Terraform,
        governance: Terraform,
        serving: bool = False,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.github = github
        self.repo = github.repo
        self.store = store
        self._policy = policy
        self.platform = platform
        self.governance = governance
        self._sleep = sleep
        # One Terraform run per configuration at a time, in this process.
        # Terraform's own state lock covers other processes.
        self._turns = {"platform": asyncio.Lock(), "governance": asyncio.Lock()}
        self._tasks: set[asyncio.Task[None]] = set()
        # Only the running server may call an apply interrupted: --check runs
        # beside it, and must leave its apply alone.
        self._recovered = not serving

    # ---- helpers --------------------------------------------------------------

    def _need_store(self) -> Store:
        if self.store is None or self.store.setup_problem():
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "Plans and applies need the ops store, and it isn't set up.",
                remediation="Set up the ops store (docs/ops/events.md).",
            )
        return self.store

    async def _store_call(self, call: Awaitable[Any]) -> Any:
        try:
            return await call
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err

    async def _ready_store(self) -> Store:
        """The store at this code's schema, without applies a stopped server left."""
        store = self._need_store()
        await self._store_call(store.require_schema())
        if not self._recovered:
            ids = await self._store_call(deployments.interrupt_apply(store))
            self._recovered = True
            if ids:
                logger.warning("Marked interrupted applies as failed: %s", ids)
        return store

    @asynccontextmanager
    async def _turn(self, config: str) -> AsyncIterator[None]:
        lock = self._turns[config]
        try:
            await asyncio.wait_for(lock.acquire(), timeout=TURN_WAIT_S)
        except asyncio.TimeoutError as err:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"Terraform is busy with {config}.",
                remediation="Try again in a minute; get_plan_status shows a running "
                "apply.",
                retry_safe=True,
            ) from err
        try:
            yield
        finally:
            lock.release()

    def _scratch(self, name: str) -> Path:
        """A file for a plan that is only read and then deleted."""
        folder = self.settings.plans_dir
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.chmod(0o700)
        return folder / f".{name}-{secrets.token_hex(6)}.tfplan"

    def plan_file(self, plan_id: int) -> Path:
        return self.settings.plans_dir / f"platform-{plan_id}.tfplan"

    async def _git(self, *args: str) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(self.settings.checkout),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(process.communicate(), timeout=30)
        return process.returncode or 0, out.decode(errors="replace")

    async def head(self) -> tuple[str, list[str]]:
        """The checkout's commit, and watched files that differ from it."""
        code, commit = await self._git("rev-parse", "HEAD")
        status_code, status = await self._git("status", "--porcelain", "--", *WATCHED)
        if code or status_code:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"{self.settings.checkout} isn't a git checkout this account can read.",
                retry_safe=False,
            )
        dirty = [line[3:].strip('"') for line in status.splitlines() if line.strip()]
        return commit.strip(), dirty

    async def checkout(self) -> Checkout:
        commit, dirty = await self.head()
        branch = self.settings.default_branch
        try:
            ahead = await self.github.get_json(
                f"/repos/{self.repo}/compare/{commit}...{branch}"
            )
        except OpsError as err:
            unknown = err.code != ErrorCode.NOT_FOUND  # NOT_FOUND: never pushed
            return Checkout(commit, dirty, None if unknown else False)
        return Checkout(
            commit,
            dirty,
            ahead.get("status") in ("ahead", "identical"),
            [
                f["filename"]
                for f in ahead.get("files") or []
                if f["filename"].startswith(tuple(f"{path}/" for path in WATCHED))
            ],
        )

    # ---- plans ----------------------------------------------------------------

    async def plan(
        self, *, requested_by: str, correlation_id: str | None
    ) -> PlatformPlan:
        store = await self._ready_store()
        async with self._turn("platform"):
            checkout = await self.checkout()
            scratch = self._scratch("new")
            try:
                result = await self.platform.plan(
                    scratch,
                    what="plan the platform",
                    timeout_s=self.settings.plan_timeout_s,
                )
                contents = await self.platform.read(
                    scratch, timeout_s=self.settings.plan_timeout_s
                )
                blockers = checkout.blockers(self.settings.default_branch)
                volumes = [
                    c.address
                    for c in contents.changes
                    if c.type == "docker_volume" and c.action in ("destroy", "replace")
                ]
                if volumes:
                    blockers.append(
                        f"it would destroy {', '.join(volumes)} and the data in it: "
                        "Christopher does that by hand, after a backup"
                    )
                notes = [
                    f"{address} is {difference}, and Terraform can't fix that "
                    "(check_drift says how)"
                    for address, difference in sorted(contents.networks.items())
                ]
                counts = contents.counts
                answer: dict[str, Any] = {
                    "commit": checkout.commit,
                    "counts": PlanCounts(
                        imported=counts["import"],
                        add=counts["add"],
                        change=counts["change"],
                        destroy=counts["destroy"],
                    ),
                    "changes": [
                        PlannedChange(
                            address=c.address,
                            action=c.action,
                            attributes=_diffs(c),
                            replaces_because=list(c.replaces_because),
                        )
                        for c in contents.changes
                    ],
                    "effects": effects(contents),
                    "blockers": blockers,
                    "notes": notes,
                }
                if result.code == 0:
                    return PlatformPlan(
                        plan=None,
                        target=None,
                        fingerprint=None,
                        summary="Nothing to change: the platform matches the "
                        f"configuration at {checkout.commit[:12]}."
                        + (f" Note: {'; '.join(notes)}." if notes else ""),
                        **answer,
                    )
                digest = sha256_of(scratch)
                plan_id = await self._store_call(
                    plans.save(
                        store,
                        sha256=digest,
                        content=contents.content_hash(),
                        commit_sha=checkout.commit,
                        details={
                            "counts": counts,
                            "changes": [
                                {
                                    "address": c.address,
                                    "action": c.action,
                                    "attributes": [d.model_dump() for d in _diffs(c)],
                                }
                                for c in contents.changes
                            ],
                            "effects": answer["effects"],
                            "blockers": blockers,
                        },
                        requested_by=requested_by,
                        correlation_id=correlation_id,
                    )
                )
                scratch.rename(self.plan_file(plan_id))
            finally:
                scratch.unlink(missing_ok=True)
            self._prune()
        target = f"platform:{plan_id}"
        return PlatformPlan(
            plan=plan_id,
            target=target,
            fingerprint=digest[:40],
            summary=f"Plan {plan_id}: {counted(counts)}. "
            + (
                f"Blocked: {'; '.join(blockers)}."
                if blockers
                else "Needs Christopher's approval: request_approval on cicd, action "
                f"apply, target {target}."
            ),
            **answer,
        )

    def _prune(self) -> None:
        """Plan files hold the whole state: keep only the newest few."""
        files = sorted(
            self.settings.plans_dir.glob("platform-*.tfplan"),
            key=lambda path: path.stat().st_mtime,
        )
        for old in files[: -self.settings.plans_kept]:
            old.unlink(missing_ok=True)

    async def check_apply(self, plan_id: int) -> plans.Plan:
        """The plan, if it may be applied now; every reason not to is an error.

        Runs before the approval is looked at, so a call that can't go ahead
        doesn't use it up, and again when the apply starts.
        """
        store = await self._ready_store()
        plan = await self._store_call(plans.get(store, plan_id))
        if plan is None:
            raise OpsError(
                ErrorCode.NOT_FOUND,
                f"No platform plan {plan_id}.",
                remediation="plan_changes makes one.",
            )

        def refuse(why: str, retry_safe: bool = False) -> OpsError:
            return OpsError(
                ErrorCode.CONFLICT,
                f"Can't apply plan {plan_id}: {why}.",
                remediation="Try again when it has finished."
                if retry_safe
                else "Call plan_changes for a new plan, and ask for its approval.",
                retry_safe=retry_safe,
            )

        if problem := plan.problem(self._policy().approvals.expire_hours):
            raise refuse(problem)
        file = self.plan_file(plan_id)
        if not file.is_file():
            raise refuse("its file is gone (only the newest plans are kept)")
        if sha256_of(file) != plan.sha256:
            logger.error("Plan file %s doesn't match its recorded hash", file)
            raise refuse("its file isn't the one that was saved (the hash differs)")
        # The containers mount files from the checkout, so what they'd get
        # must still be what the plan was made from.
        commit, dirty = await self.head()
        if dirty:
            raise refuse(f"uncommitted changes in {', '.join(dirty[:5])}")
        if commit != plan.commit_sha:
            code, _ = await self._git(
                "diff", "--quiet", plan.commit_sha, commit, "--", *WATCHED
            )
            if code:
                raise refuse("the configuration changed after it was made")
        active = await self._store_call(deployments.running(store))
        if active is not None:
            raise refuse(f"{active.kind} #{active.id} is running", retry_safe=True)
        return plan

    # ---- applies --------------------------------------------------------------

    async def start_apply(
        self,
        plan_id: int,
        *,
        requested_by: str,
        correlation_id: str | None,
        approval_run_id: int,
    ) -> ApplyStarted:
        plan = await self.check_apply(plan_id)
        store = self._need_store()
        deployment_id = await self._store_call(
            deployments.start(
                store,
                kind=deployments.APPLY,
                sha=plan.commit_sha,
                previous_sha=None,
                requested_by=requested_by,
                correlation_id=correlation_id,
                approval_run_id=approval_run_id,
                service=plan.target,
            )
        )
        if deployment_id is None:
            raise OpsError(
                ErrorCode.CONFLICT,
                "A deployment started a moment ago; one at a time.",
                retry_safe=True,
            )
        if not await self._store_call(plans.link(store, plan_id, deployment_id)):
            await self._store_call(
                deployments.finish(
                    store, deployment_id, "failed", "the plan was already used"
                )
            )
            raise OpsError(ErrorCode.CONFLICT, f"Plan {plan_id} was already used.")
        task = asyncio.create_task(self._run(deployment_id, plan))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return ApplyStarted(
            plan=plan_id,
            deployment_id=deployment_id,
            status="applying",
            message=f"Applying plan {plan_id} (#{deployment_id}); get_plan_status "
            "shows its steps.",
        )

    async def wait_idle(self) -> None:
        """Waits for a background apply (tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _record(self, call: Callable[[], Awaitable[Any]], patient: bool) -> None:
        """Writes to the store. The apply may just have restarted it, so the
        result is tried for a few minutes; a step isn't worth waiting for."""
        waited = 0
        while True:
            try:
                await call()
                return
            except StoreError as err:
                if not patient or waited >= STORE_RETRY_S:
                    logger.warning("Couldn't record the apply: %s", err)
                    return
            await self._sleep(3)
            waited += 3

    async def _run(self, deployment_id: int, plan: plans.Plan) -> None:
        store = self._need_store()
        steps: list[dict[str, Any]] = []
        file = self.plan_file(plan.id)
        scratch: Path | None = None

        async def step(name: str, work: Callable[[], Awaitable[str]]) -> None:
            entry: dict[str, Any] = {
                "name": name,
                "status": "running",
                "detail": "",
                "started_at": now(),
                "finished_at": None,
            }
            steps.append(entry)

            async def save() -> None:
                await deployments.save_steps(store, deployment_id, steps)

            await self._record(save, patient=False)
            try:
                entry.update(status="ok", detail=await work())
            except OpsError as err:
                detail = err.context.get("terraform") or err.message
                entry.update(status="failed", detail=detail)
                raise
            except Exception as err:
                entry.update(status="failed", detail=type(err).__name__)
                raise
            finally:
                entry["finished_at"] = now()
                await self._record(save, patient=False)

        async def backup() -> str:
            process = await asyncio.create_subprocess_exec(
                "bash",
                str(self.settings.checkout / "infra/terraform/backup-state.sh"),
                str(self.settings.state_file),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out, _ = await asyncio.wait_for(process.communicate(), timeout=60)
            text = out.decode(errors="replace").strip()
            if process.returncode:
                raise OpsError(
                    ErrorCode.INTERNAL, f"The state backup failed: {text[:300]}"
                )
            return f"state saved as {Path(text.split()[-1]).name}"

        async def apply() -> str:
            if sha256_of(file) != plan.sha256:
                raise OpsError(ErrorCode.CONFLICT, "The plan file changed.")
            result = await self.platform.apply(
                file, timeout_s=self.settings.apply_timeout_s
            )
            if result.code:
                raise self.platform.failure(f"apply plan {plan.id}", result)
            done = _COMPLETE.search(result.out)
            return done[1] if done else "applied"

        async def check() -> str:
            nonlocal scratch
            scratch = self._scratch("check")
            try:
                result = await self.platform.plan(
                    scratch,
                    what="check the result",
                    timeout_s=self.settings.plan_timeout_s,
                )
                if result.code == 0:
                    return NOTHING_LEFT
                left = await self.platform.read(
                    scratch, timeout_s=self.settings.plan_timeout_s
                )
                return f"a new plan still has {counted(left.counts)}: see check_drift"
            except OpsError as err:  # the apply itself succeeded
                return f"couldn't check: {err.message}"

        status, error = "succeeded", None
        try:
            async with self._turn("platform"):
                await step("backup", backup)
                await step("apply", apply)
                await step("check", check)
        except OpsError as err:
            status, error = "failed", steps[-1]["detail"] if steps else err.message
            if steps and steps[-1]["name"] == "apply":
                error += " (part of it may be done: check_drift shows what is left)"
        except Exception as err:  # noqa: BLE001 - never leave the lock held
            logger.exception("Apply #%s failed", deployment_id)
            status, error = "failed", f"internal error: {type(err).__name__}"
        finally:
            file.unlink(missing_ok=True)  # it holds the state, and works once
            if scratch is not None:
                scratch.unlink(missing_ok=True)

        async def finish() -> None:
            await deployments.save_steps(store, deployment_id, steps)
            await deployments.finish(store, deployment_id, status, error)

        await self._record(finish, patient=True)
        logger.info("Apply #%s of plan %s: %s", deployment_id, plan.id, status)

    async def status(self, plan_id: int | None) -> PlanStatus:
        store = await self._ready_store()
        plan = await self._store_call(
            plans.latest(store) if plan_id is None else plans.get(store, plan_id)
        )
        if plan is None:
            raise OpsError(
                ErrorCode.NOT_FOUND,
                "No platform plan yet." if plan_id is None else f"No plan {plan_id}.",
                remediation="plan_changes makes one.",
            )
        return await self._status(store, plan)

    async def _status(self, store: Store, plan: plans.Plan) -> PlanStatus:
        row = None
        if plan.deployment_id is not None:
            row = await self._store_call(deployments.get(store, plan.deployment_id))
        steps = [ApplyStep(**s) for s in row.steps] if row else []
        problem = plan.problem(self._policy().approvals.expire_hours)
        counts = plan.details.get("counts") or {}
        text = {
            "planned": f"Plan {plan.id} ({counted(counts)}) "
            + (
                f"can't be used: {problem}."
                if problem
                else "is waiting for an approval."
            ),
            "applying": f"Plan {plan.id} is being applied"
            + (f" ({steps[-1].name})" if steps else "")
            + ".",
            "applied": f"Plan {plan.id} was applied: "
            + "; ".join(s.detail for s in steps if s.name != "backup")
            + ".",
            "failed": f"Plan {plan.id} failed: {row.error if row else 'unknown'}",
        }[plan.status]
        return PlanStatus(
            plan=plan.id,
            status=plan.status,
            target=plan.target,
            fingerprint=plan.fingerprint,
            commit=plan.commit_sha,
            requested_by=plan.requested_by,
            created_at=plan.created_at.isoformat(timespec="seconds"),
            problem=problem,
            deployment_id=plan.deployment_id,
            approval_run_id=row.approval_run_id if row else None,
            steps=steps,
            error=row.error if row else None,
            summary=text,
        )

    # ---- drift ----------------------------------------------------------------

    async def drift(self, which: str) -> DriftReport:
        commit, dirty = await self.head()
        platform = (
            await self._drift("platform", self._platform_drift)
            if which in ("platform", "both")
            else None
        )
        governance = (
            await self._drift("governance", self._governance_drift)
            if which in ("governance", "both")
            else None
        )
        if platform is not None and dirty:
            platform.notes.append(
                f"Compared with uncommitted changes in {', '.join(dirty[:5])}."
            )
        parts = [report for report in (platform, governance) if report is not None]
        return DriftReport(
            commit=commit,
            drift=any(report.status == "drift" for report in parts),
            platform=platform,
            governance=governance,
            summary=" ".join(report.summary for report in parts),
        )

    async def _drift(
        self,
        config: str,
        compare: Callable[[], Awaitable[Compared]],
    ) -> ConfigDrift:
        """One comparison; an error makes it `unknown`, never `in_sync`."""
        try:
            async with self._turn(config):
                found = await compare()
        except OpsError as err:
            reason = str(err.context.get("terraform") or err.message)
            return ConfigDrift(
                config=config,
                status="unknown",
                items=[],
                fingerprint=None,
                notes=[err.remediation],
                summary=f"{config.capitalize()}: unknown. {reason}",
            )
        items = found.items
        return ConfigDrift(
            config=config,
            status="drift" if items else "in_sync",
            items=items,
            fingerprint=drift_fingerprint(items, found.content),
            earlier=found.earlier,
            edited_at=found.edited_at,
            link=found.link,
            notes=found.notes,
            summary=f"{config.capitalize()}: "
            + (
                f"{len(items)} difference(s): "
                + "; ".join(f"{i.resource} {i.what} ({i.cause})" for i in items[:5])
                if items
                else "in sync"
            )
            + ".",
        )

    async def _platform_drift(self) -> Compared:
        scratch = self._scratch("drift")
        try:
            # No lock: looking must not get in the way of an apply by hand.
            await self.platform.plan(
                scratch,
                what="compare the platform",
                timeout_s=self.settings.plan_timeout_s,
                lock=False,
            )
            contents = await self.platform.read(
                scratch, timeout_s=self.settings.plan_timeout_s
            )
        finally:
            scratch.unlink(missing_ok=True)
        items = [
            DriftItem(
                resource=c.address,
                what=_in_words(c),
                cause="by hand" if contents.by_hand(c) else "not applied",
                attributes=_diffs(c),
                by_plan=True,
                fix="plan_changes, then an approved apply_changes",
            )
            for c in contents.changes
        ]
        items += [
            DriftItem(
                resource=address,
                what=f"is {difference}",
                cause="by hand",
                attributes=[],
                by_plan=False,
                fix="Terraform doesn't compare networks (D92): undo it with docker "
                "network connect or disconnect, as lmops",
            )
            for address, difference in sorted(contents.networks.items())
        ]
        notes = []
        checkout = await self.checkout()
        if checkout.behind:
            notes.append(
                f"{self.settings.default_branch} has newer platform files "
                f"({', '.join(checkout.behind[:5])}): git pull, as lmops, and the next "
                "check plans them."
            )
        return Compared(
            items,
            contents.content_hash(),
            notes,
            earlier=await self._earlier(contents) if contents.changes else None,
        )

    async def _earlier(self, contents: PlanContents) -> EarlierPlan | None:
        """What became of the last plan for exactly this change (item 15b).
        Best effort: without the store the comparison itself still stands."""
        if self.store is None or self.store.setup_problem():
            return None
        try:
            store = await self._ready_store()
            found = await plans.same_change(store, contents.content_hash())
            if found is None:
                return None
            worked = None
            if found.plan.deployment_id is not None and found.plan.status == "applied":
                row = await deployments.get(store, found.plan.deployment_id)
                last = row.steps[-1] if row and row.steps else {}
                worked = last.get("detail") == NOTHING_LEFT
        except (OpsError, StoreError) as err:
            logger.warning("Couldn't look for an earlier plan: %s", err)
            return None
        return EarlierPlan(
            plan=found.plan.id,
            status=found.plan.status,
            request_id=found.request_id,
            requested_by=found.requested_by,
            hours=round(
                (datetime.now(timezone.utc) - found.plan.created_at).total_seconds()
                / 3600,
                1,
            ),
            worked=worked,
        )

    async def _governance_drift(self) -> Compared:
        """Terraform's plan from no state at all: the import blocks bring in
        what GitHub has, and anything else than an import is a difference. It
        signs in with this server's read-only token (D91)."""
        by_hand = (
            "Christopher decides: change it back in GitHub's settings, or change "
            "infra/terraform/governance in a pull request and apply it himself"
        )
        items: list[DriftItem] = []
        allowed: list[dict[str, Any]] = []
        try:
            found = await self.github.get_json(
                f"/repos/{self.repo}/environments/{ENVIRONMENT}"
                "/deployment-branch-policies",
                {"per_page": 100},
            )
            allowed = found.get("branch_policies") or []
        except OpsError as err:
            if err.code != ErrorCode.NOT_FOUND:
                raise
        branch = self.settings.default_branch
        policy_id = next((p["id"] for p in allowed if p.get("name") == branch), None)
        for extra in sorted(
            str(p.get("name")) for p in allowed if p.get("name") != branch
        ):
            items.append(
                DriftItem(
                    resource=f"{ENVIRONMENT} deployment branches",
                    what=f"also allows {extra}",
                    cause="in GitHub",
                    attributes=[],
                    by_plan=False,
                    fix=by_hand,
                )
            )
        variables = {POLICY_VARIABLE: str(policy_id)} if policy_id else {}
        env = {"GITHUB_TOKEN": await self.github.token("read")}
        scratch = self._scratch("governance")
        try:
            result = await self.governance.plan(
                scratch,
                what="compare the GitHub settings",
                timeout_s=self.settings.plan_timeout_s,
                variables=variables,
                env=env,
                lock=False,
                missing_ok=True,
            )
            if result.code in (0, 2):
                contents = await self.governance.read(
                    scratch, timeout_s=self.settings.plan_timeout_s, env=env
                )
                changes = [c for c in contents.changes if c.action != "import"]
                content = contents.content_hash()
            else:  # Terraform stops at an import that isn't there
                changes = [
                    Change(address, address.split(".")[0], "create")
                    for address in missing_imports(result.err)
                ]
                content = ""
        finally:
            scratch.unlink(missing_ok=True)
        items += [
            DriftItem(
                resource=c.address,
                what=_in_words(c),
                cause="in GitHub",
                attributes=_diffs(c),
                by_plan=False,
                fix=by_hand,
            )
            for c in changes
        ]
        edited = await self._ruleset_edited()
        ruleset = any("ruleset" in item.resource for item in items) or not items
        return Compared(
            items,
            content,
            [
                f"Ruleset {RULESET} was last edited {edited or 'at an unknown time'}. "
                "Who may bypass it isn't visible to this server: if that date is new "
                "to you, look at the bypass list in GitHub."
            ],
            edited_at=edited,
            link=f"https://github.com/{self.repo}/settings/"
            + ("rules" if ruleset else "environments"),
        )

    async def _ruleset_edited(self) -> str | None:
        """GitHub shows who may bypass a ruleset only to its admins, so a new
        bypass can't be seen from here; its edit date can (D91)."""
        try:
            for ruleset in await self.github.get_json(f"/repos/{self.repo}/rulesets"):
                if ruleset.get("name") == RULESET:
                    return ruleset.get("updated_at")
        except OpsError as err:
            logger.warning("Couldn't read the ruleset's edit date: %s", err.message)
        return None

    # ---- state ----------------------------------------------------------------

    async def state(self) -> StateSummary:
        """Read straight from the state file, taking names only: no value, and
        nothing else in the file, leaves this function."""
        path = self.settings.state_file
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            changed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        except (OSError, ValueError) as err:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"Can't read the platform's state ({type(err).__name__}).",
                remediation="Set the platform up first (docs/ops/platform.md, part B).",
                retry_safe=False,
            ) from err
        protected = await self._protected()
        resources = [
            StateResource(address=address, protected=address in protected)
            for address in sorted(
                f"{r['type']}.{r['name']}"
                for r in data.get("resources") or []
                if r.get("mode") == "managed"
            )
        ]
        backups = sorted((path.parent / "backups").glob(f"{path.stem}-*.tfstate"))
        last = None
        if self.store is not None and not self.store.setup_problem():
            try:
                store = await self._ready_store()
                if plan := await plans.latest(store):
                    last = await self._status(store, plan)
            except (OpsError, StoreError) as err:
                logger.warning("No plan in the state summary: %s", err)
        serial = int(data.get("serial") or 0)
        return StateSummary(
            serial=serial,
            terraform_version=str(data.get("terraform_version") or "unknown"),
            changed_at=changed.isoformat(timespec="seconds"),
            resources=resources,
            backups=len(backups),
            newest_backup=backups[-1].name if backups else None,
            last_plan=last,
            summary=f"{len(resources)} resources, state serial {serial}, last changed "
            f"{changed:%Y-%m-%d %H:%M} UTC; {len(backups)} backup(s)."
            + (f" {last.summary}" if last else ""),
        )

    async def _protected(self) -> set[str]:
        """Resources with prevent_destroy, from the configuration itself."""
        found: set[str] = set()
        for path in sorted(self.settings.platform_dir.glob("*.tf")):
            address = None
            for line in path.read_text(encoding="utf-8").splitlines():
                start = re.match(r'resource "([a-z0-9_]+)" "([A-Za-z0-9_-]+)"', line)
                if start:
                    address = f"{start[1]}.{start[2]}"
                elif address and re.match(r"\s+prevent_destroy\s*=\s*true", line):
                    found.add(address)
        return found


def _in_words(change: Change) -> str:
    """What differs, starting from what is really there."""
    if change.action == "create":
        return "is missing"
    if change.action in ("destroy", "forget"):
        return "isn't in the configuration any more"
    if change.action == "import":
        return "isn't in the state yet"
    shown = [
        "is stopped, and should run"
        if a.name == "must_run"
        else f"has {a.name} {a.before}, and should have {a.after}"
        if a.before is not None and a.after is not None
        else f"has a different {a.name}"
        for a in change.attributes[:3]
    ]
    more = len(change.attributes) - 3
    return "; ".join(shown or ["differs"]) + (f"; and {more} more" if more > 0 else "")
