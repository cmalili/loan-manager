"""The `cicd` server's approval tools (item 8, docs/ops/approvals.md).

- assess_change_risk: the risk score of a pull request or a commit.
- request_approval: starts `approval.yml`, whose first job shows the request
  (action, target, fingerprint, risk) and whose second job waits for
  Christopher in the `staging-approval` environment.
- check_approval: what GitHub says about a request now.
- The gate for grants marked `approval: required`: the fingerprint of the
  call's exact target, worked out here from GitHub's current state.

The server's GitHub App starts the approval runs, so only a run started by
`<app>[bot]` counts (ops/common/approvals.py checks that, and the rest).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from ops.common import deployments, plans
from ops.common.approvals import (
    ACTIONS,
    MAX_CLEANUP,
    WORKFLOW_FILE,
    ApprovalGate,
    ApprovalVerifier,
    Request,
    Subject,
    branch_list_fingerprint,
    get_request,
    latest_request,
    new_request_id,
    recent_requests,
    save_request,
    superseded_requests,
    used,
    valid_request_id,
)
from ops.common.errors import ErrorCode, OpsError
from ops.common.inputs import _check_branch
from ops.common.markdown import code, prose
from ops.common.policy import Policy
from ops.common.risk import ChangedFile, assess
from ops.common.store import Store, StoreError
from ops.servers.cicd.models import (
    ApprovalList,
    ApprovalRequestResult,
    ApprovalStatus,
    RiskAssessment,
    RiskFactorInfo,
)

_PR = re.compile(r"^pr:(\d{1,7})$")
_RUN = re.compile(r"^run:(\d{1,20})$")
_COMMIT = re.compile(r"^commit:([0-9a-f]{40})$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
MAX_FILES = 300
SUMMARY_CHARS = 6000
PLAN_CHANGES_SHOWN = 25


def _cell(text: str) -> str:
    return text.replace("\n", " ").replace("|", "\\|")


def _counts(counts: dict[str, Any]) -> str:
    imported = counts.get("import") or 0
    return (f"{imported} to import, " if imported else "") + (
        f"{counts.get('add', 0)} to add, {counts.get('change', 0)} to change, "
        f"{counts.get('destroy', 0)} to destroy"
    )


class ApprovalService:
    def __init__(
        self,
        service: Any,  # CicdService: its GitHub client, repo and default branch
        store: Store | None,
        policy: Callable[[], Policy],
        app_slug: str,
    ) -> None:
        self.service = service
        self.github = service.github
        self.repo = service.repo
        self.default_branch = service.default_branch
        self.store = store
        self._policy = policy
        self.app_slug = app_slug

    def verifier(self) -> ApprovalVerifier:
        return ApprovalVerifier(
            self.github,
            repo=self.repo,
            app_slug=self.app_slug,
            default_branch=self.default_branch,
            settings=self._policy().approvals,
        )

    def gate(self) -> ApprovalGate:
        return ApprovalGate(
            store=self.store,
            verifier=self.verifier,
            subject_for=self.subject_for_tool,
            hours=lambda: self._policy().approvals.expire_hours,
        )

    # ---- fingerprints: always worked out here -------------------------------------

    async def subject(
        self, action: str, target: str, branches: list[str] | None = None
    ) -> Subject:
        if action not in ACTIONS:
            raise OpsError(
                ErrorCode.INVALID_INPUT,
                f"No approvals for {action!r} yet.",
                context={"actions": sorted(ACTIONS)},
            )
        if action == "cleanup":
            shas = await self.branch_shas(branches or [])
            if target != f"branches:{len(shas)}":
                raise OpsError(
                    ErrorCode.INVALID_INPUT,
                    f"For cleanup, target is branches:{len(shas)} (how many branches).",
                )
            return Subject(action, target, branch_list_fingerprint(shas))
        if branches:
            raise OpsError(
                ErrorCode.INVALID_INPUT, "branches is only for the cleanup action."
            )
        if action == "apply":
            plan = await self.platform_plan(target)
            return Subject(action, plan.target, plan.fingerprint)
        # GitHub's own answers (404 and the rest) arrive as OpsErrors already.
        if action in ("deploy", "rollback"):
            match = _COMMIT.match(target)
            if not match:
                raise OpsError(
                    ErrorCode.INVALID_INPUT,
                    f"For {action}, target is commit:<the full 40-character SHA>.",
                )
            commit = await self.github.get_json(
                f"/repos/{self.repo}/commits/{match[1]}"
            )
            return Subject(action, target, commit["sha"])
        if action == "merge":
            match = _PR.match(target)
            if not match:
                raise OpsError(
                    ErrorCode.INVALID_INPUT, "For merge, target is pr:<number>."
                )
            pr = await self.github.get_json(f"/repos/{self.repo}/pulls/{match[1]}")
            if pr.get("state") != "open":
                raise OpsError(
                    ErrorCode.CONFLICT, f"Pull request #{match[1]} isn't open."
                )
            return Subject(action, target, pr["head"]["sha"])
        if action == "trigger_pipeline":
            try:
                if not _BRANCH.match(target):
                    raise ValueError("not a valid git branch name")
                branch = _check_branch(target)
            except ValueError as err:
                raise OpsError(ErrorCode.INVALID_INPUT, f"target: {err}") from err
            commit = await self.github.get_json(
                f"/repos/{self.repo}/commits/heads/{quote(branch, safe='/')}"
            )
            return Subject(action, branch, commit["sha"])
        match = _RUN.match(target)
        if not match:
            raise OpsError(
                ErrorCode.INVALID_INPUT, f"For {action}, target is run:<run id>."
            )
        run = await self.github.get_json(f"/repos/{self.repo}/actions/runs/{match[1]}")
        return Subject(action, target, f"{match[1]}:{run.get('run_attempt') or 1}")

    async def platform_plan(self, target: str) -> plans.Plan:
        """The saved plan an apply request names, if it can still be applied
        (item 15a). The iac server wrote the record; before it applies, it
        hashes the plan file again, so this is a lookup, not trust (D88)."""
        store = self._need_store()
        try:
            await store.require_schema()
            plan = await plans.by_target(store, target)
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err
        if problem := plan.problem(self._policy().approvals.expire_hours):
            raise OpsError(
                ErrorCode.CONFLICT,
                f"Nothing to approve: {problem}.",
                remediation="Call plan_changes on the iac server for a new plan.",
            )
        return plan

    def _plan_page(self, plan: plans.Plan) -> tuple[list[str], list[str]]:
        """What Christopher reads before he approves an apply: rows, then sections."""
        details = plan.details
        counts = details.get("counts") or {}
        rows = [
            f"| Plan | {_cell(prose(_counts(counts), 200))} |",
            f"| Configuration | {code('infra/terraform/platform')} at "
            f"{code(plan.commit_sha[:12])} on {code(self.default_branch)} |",
        ]
        sections = ["", "### What Terraform will do", ""]
        sections += ["| Resource | Action | What changes |", "|---|---|---|"]
        changes = details.get("changes") or []
        for change in changes[:PLAN_CHANGES_SHOWN]:
            what = ", ".join(
                code(a["name"])
                + (
                    f": {code(str(a['before']))} → {code(str(a['after']))}"
                    if a.get("after") is not None
                    else ""
                )
                for a in change.get("attributes") or []
            )
            sections.append(
                f"| {_cell(code(change['address']))} | {_cell(code(change['action']))} "
                f"| {_cell(what) or '-'} |"
            )
        if not changes:
            sections.append("| none | - | only outputs change |")
        if len(changes) > PLAN_CHANGES_SHOWN:
            sections.append(f"| and {len(changes) - PLAN_CHANGES_SHOWN} more | | |")
        if effects := details.get("effects"):
            sections += ["", "### Effects", ""]
            sections += [f"- {prose(str(effect), 300)}" for effect in effects]
        return rows, sections

    async def branch_shas(self, branches: list[str]) -> dict[str, str]:
        """The commit each branch to delete points at now (item 14a, D80)."""
        if not 1 <= len(branches) <= MAX_CLEANUP or len(set(branches)) != len(branches):
            raise OpsError(
                ErrorCode.INVALID_INPUT,
                f"For cleanup, give 1 to {MAX_CLEANUP} different branch names.",
            )
        shas: dict[str, str] = {}
        for name in branches:
            try:
                if not _BRANCH.match(name):
                    raise ValueError("not a valid git branch name")
                _check_branch(name)
            except ValueError as err:
                raise OpsError(ErrorCode.INVALID_INPUT, f"{name!r}: {err}") from err
            if name == self.default_branch:
                raise OpsError(ErrorCode.PERMISSION_DENIED, f"{name} is never deleted.")
            ref = await self.github.get_json(
                f"/repos/{self.repo}/git/ref/heads/{quote(name, safe='/')}"
            )
            shas[name] = ref["object"]["sha"]
        return shas

    async def subject_for_tool(self, tool: str, arguments: dict[str, Any]) -> Subject:
        """The subject of a call that needs an approval (the gate's question)."""
        if tool == "trigger_pipeline":
            branch = arguments.get("branch")
            if not isinstance(branch, str):
                raise OpsError(ErrorCode.INVALID_INPUT, "branch is required.")
            return await self.subject(tool, branch)
        if tool in ("rerun_failed_jobs", "cancel_pipeline"):
            run_id = arguments.get("run_id")
            if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
                raise OpsError(ErrorCode.INVALID_INPUT, "run_id is required.")
            return await self.subject(tool, f"run:{run_id}")
        raise OpsError(
            ErrorCode.APPROVAL_REQUIRED,
            f"{tool} needs an approval, and this server has no approval rule for it.",
        )

    # ---- risk ---------------------------------------------------------------------

    async def _ci_state(self, sha: str) -> str:
        data = await self.github.get_json(
            f"/repos/{self.repo}/actions/workflows/ci.yml/runs",
            {"head_sha": sha, "per_page": 1},
        )
        runs = data.get("workflow_runs") or []
        if not runs:
            return "none"
        run = runs[0]
        if run.get("status") != "completed":
            return "running"
        return str(run.get("conclusion") or "unknown")

    async def assess(self, *, pr: int | None, commit: str | None) -> RiskAssessment:
        if (pr is None) == (commit is None):
            raise OpsError(ErrorCode.INVALID_INPUT, "Give pr or commit, not both.")
        files: list[ChangedFile] = []
        if pr is not None:
            info = await self.github.get_json(f"/repos/{self.repo}/pulls/{pr}")
            head = info["head"]["sha"]
            target = f"pr:{pr}"
            for page in range(1, MAX_FILES // 100 + 1):
                batch = await self.github.get_json(
                    f"/repos/{self.repo}/pulls/{pr}/files",
                    {"per_page": 100, "page": page},
                )
                files += [
                    ChangedFile(
                        f["filename"], f.get("additions", 0), f.get("deletions", 0)
                    )
                    for f in batch
                ]
                if len(batch) < 100:
                    break
        else:
            assert commit is not None
            if not _SHA.match(commit):
                raise OpsError(
                    ErrorCode.INVALID_INPUT, "commit is a full 40-character SHA."
                )
            info = await self.github.get_json(f"/repos/{self.repo}/commits/{commit}")
            head, target = info["sha"], commit
            files = [
                ChangedFile(f["filename"], f.get("additions", 0), f.get("deletions", 0))
                for f in info.get("files", [])
            ]
        risk = assess(files, threshold=self._policy().approvals.risk_threshold)
        ci = await self._ci_state(head)
        factors = [
            RiskFactorInfo(
                name=f.name, weight=f.weight, reason=f.reason, files=list(f.files)
            )
            for f in risk.factors
        ]
        named = (
            ", ".join(f"{f.name} {f.weight}" for f in risk.factors) or "nothing risky"
        )
        return RiskAssessment(
            target=target,
            head_sha=head,
            score=risk.score,
            level=risk.level,
            threshold=risk.threshold,
            needs_approval=risk.needs_approval,
            factors=factors,
            files_changed=risk.files_changed,
            lines_changed=risk.lines_changed,
            ci_state=ci,
            summary=(
                f"Risk {risk.score} ({risk.level}): {named}. "
                + (
                    f"Needs an approval (threshold {risk.threshold})."
                    if risk.needs_approval
                    else f"Below the approval threshold ({risk.threshold})."
                )
                + f" CI: {ci}."
            ),
        )

    # ---- requests -----------------------------------------------------------------

    def _summary(
        self,
        request_id: str,
        subject: Subject,
        requested_by: str,
        reason: str,
        risk: RiskAssessment | None,
        extra: list[str] | None = None,
        details: list[str] | None = None,
    ) -> str:
        settings = self._policy().approvals
        lines = [
            f"## Approval request {request_id}",
            "",
            "| | |",
            "|---|---|",
            f"| Action | {code(subject.action)} ({ACTIONS[subject.action]}) |",
            f"| Target | {_cell(code(subject.target))} |",
            f"| Fingerprint | {code(subject.fingerprint)} |",
            f"| Requested by | {_cell(code(requested_by))} |",
            f"| Reason | {_cell(prose(reason, 300))} |",
            f"| Expires | {settings.expire_hours} hours after this request |",
        ]
        lines += extra or []
        if risk is not None:
            lines += [
                f"| Risk | **{risk.score} ({risk.level})**, approval needed at "
                f"{risk.threshold} or more; CI {_cell(risk.ci_state)} |",
                "",
                "### Risk factors",
                "",
                "| Factor | Weight | Why | Files |",
                "|---|---|---|---|",
            ]
            lines += [
                f"| {f.name} | {f.weight} | {_cell(f.reason)} | "
                f"{_cell(', '.join(code(x) for x in f.files[:5])) or '-'} |"
                for f in risk.factors
            ] or ["| none | 0 | nothing risky changed | - |"]
        else:
            lines.append(
                "| Risk | not scored: this action always needs an approval for this caller |"
            )
        lines += details or []
        lines += [
            "",
            "### Deciding",
            "",
            f"Approve in **Review deployments** below only if you want exactly this: "
            f"{code(subject.action)} on {_cell(code(subject.target))} at "
            f"{code(subject.fingerprint[:12])}. The server checks this run again before "
            "acting, uses the approval once, and ignores it once the target changes. "
            "Reject if anything looks wrong.",
        ]
        return "\n".join(lines)[:SUMMARY_CHARS]

    async def _deploy_risk(
        self, store: Store, sha: str
    ) -> tuple[RiskAssessment | None, list[str]]:
        """The changes between what staging runs (the ops store says) and `sha`."""
        current = await deployments.current(store)
        ci = await self._ci_state(sha)
        if current is None:
            return None, [
                "| Deployed now | nothing yet: a first deploy has nothing to compare with |",
                f"| CI | {_cell(ci)} |",
            ]
        rows = [f"| Deployed now | {code(current.sha)} |", f"| CI | {_cell(ci)} |"]
        if current.sha == sha:
            return None, rows + ["| Changes | none: this commit is the deployed one |"]
        data = await self.github.get_json(
            f"/repos/{self.repo}/compare/{current.sha}...{sha}"
        )
        if data.get("status") == "behind":
            rows.append(
                "| Direction | back to an older commit; newer migrations stay applied |"
            )
            data = await self.github.get_json(
                f"/repos/{self.repo}/compare/{sha}...{current.sha}"
            )
        files = data.get("files") or []
        risk = assess(
            [
                ChangedFile(f["filename"], f.get("additions", 0), f.get("deletions", 0))
                for f in files
            ],
            threshold=self._policy().approvals.risk_threshold,
        )
        named = (
            ", ".join(f"{f.name} {f.weight}" for f in risk.factors) or "nothing risky"
        )
        return RiskAssessment(
            target=f"commit:{sha}",
            head_sha=sha,
            score=risk.score,
            level=risk.level,
            threshold=risk.threshold,
            needs_approval=risk.needs_approval,
            factors=[
                RiskFactorInfo(
                    name=f.name, weight=f.weight, reason=f.reason, files=list(f.files)
                )
                for f in risk.factors
            ],
            files_changed=risk.files_changed,
            lines_changed=risk.lines_changed,
            ci_state=ci,
            summary=f"Risk {risk.score} ({risk.level}) against the deployed "
            f"{current.sha[:12]}: {named}.",
        ), rows

    def _need_store(self) -> Store:
        if self.store is None or self.store.setup_problem():
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "Approvals need the ops store, and it isn't set up.",
                remediation="Set up the ops store (docs/ops/events.md).",
            )
        return self.store

    async def request(
        self,
        *,
        action: str,
        target: str,
        reason: str,
        requested_by: str,
        correlation_id: str | None,
        branches: list[str] | None = None,
    ) -> ApprovalRequestResult:
        store = self._need_store()
        subject = await self.subject(action, target, branches)
        settings = self._policy().approvals
        try:
            await store.require_schema()
            existing = await latest_request(store, subject, settings.expire_hours)
            verdict = None
            if existing is not None and existing.run_id is not None:
                try:
                    verdict = await self.verifier().verify(existing.run_id, subject)
                except OpsError as err:
                    if err.code != ErrorCode.NOT_FOUND:  # a deleted run: ask afresh
                        raise
            if verdict is not None and existing is not None:
                spent = await used(store, existing.run_id)
                open_request = verdict.status in ("pending", "approved") and not spent
                # A "no" stands for this exact commit or attempt: asking again
                # needs a change, or the rejection to age past expire_hours.
                if open_request or verdict.status == "rejected":
                    message = (
                        f"Request {existing.request_id} already covers this "
                        f"({verdict.status}). {verdict.detail}"
                        if open_request
                        else f"{verdict.detail} A new request for {subject.target} needs "
                        f"a new commit or attempt, or {settings.expire_hours} hours."
                    )
                    return ApprovalRequestResult(
                        performed=False,
                        request_id=existing.request_id,
                        status=verdict.status,
                        action=action,
                        target=subject.target,
                        fingerprint=subject.fingerprint,
                        url=verdict.url,
                        risk=None,
                        expires_at=verdict.expires_at,
                        message=message,
                    )
            risk = None
            extra: list[str] = []
            details: list[str] = []
            if action == "merge":
                risk = await self.assess(
                    pr=int(subject.target.split(":")[1]), commit=None
                )
            elif action in ("deploy", "rollback"):
                risk, extra = await self._deploy_risk(store, subject.fingerprint)
            elif action == "cleanup":
                shas = await self.branch_shas(branches or [])
                details = [
                    "",
                    "### Branches to delete",
                    "",
                    "| Branch | Commit |",
                    "|---|---|",
                ]
                details += [
                    f"| {_cell(code(name))} | {code(sha[:12])} |"
                    for name, sha in sorted(shas.items())
                ]
            elif action == "apply":
                extra, details = self._plan_page(await self.platform_plan(target))
            request_id = new_request_id()
            inputs = {
                "request_id": request_id,
                "action": subject.action,
                "target": subject.target,
                "fingerprint": subject.fingerprint,
                "summary": self._summary(
                    request_id, subject, requested_by, reason, risk, extra, details
                ),
            }
            try:
                data = await self.github.send(
                    "POST",
                    f"/repos/{self.repo}/actions/workflows/{WORKFLOW_FILE}/dispatches",
                    {
                        "ref": self.default_branch,
                        "inputs": inputs,
                        "return_run_details": True,
                    },
                )
            except OpsError as err:
                if err.code == ErrorCode.NOT_FOUND:
                    raise OpsError(
                        ErrorCode.NOT_FOUND,
                        f"{WORKFLOW_FILE} isn't on {self.default_branch} yet.",
                        remediation="Merge the item 8 pull request first.",
                    ) from err
                raise
            data = data or {}
            run_id = data.get("workflow_run_id")
            url = data.get("html_url")
            await save_request(
                store,
                request_id,
                subject,
                run_id=run_id,
                url=url,
                requested_by=requested_by,
                correlation_id=correlation_id,
                risk_score=risk.score if risk else None,
                # The names Christopher is shown, for whoever deletes them (D84).
                branches=sorted(branches or []) if action == "cleanup" else None,
            )
            cancelled = await self._cancel_superseded(subject)
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err
        return ApprovalRequestResult(
            performed=True,
            request_id=request_id,
            status="pending",
            action=action,
            target=subject.target,
            fingerprint=subject.fingerprint,
            url=url,
            risk=risk,
            expires_at=None,
            message=(
                f"Asked Christopher to approve {action} on {subject.target} at "
                f"{subject.fingerprint[:12]}"
                + (f" ({url})" if url else "")
                + f". It expires after {settings.expire_hours} hours; "
                "check_approval shows where it stands."
                + (
                    f" Cancelled {cancelled} older request(s) for an earlier commit or "
                    "attempt that were still waiting."
                    if cancelled
                    else ""
                )
            ),
        )

    async def check(self, *, request_id: str) -> ApprovalStatus:
        if not valid_request_id(request_id):
            raise OpsError(
                ErrorCode.INVALID_INPUT, "request_id looks like apr-0123456789ab."
            )
        store = self._need_store()
        try:
            await store.require_schema()
            request = await get_request(store, request_id)
            if request is None:
                raise OpsError(
                    ErrorCode.NOT_FOUND, f"No approval request {request_id}."
                )
            return await self._status(store, request)
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err

    async def recent(self, *, hours: int) -> ApprovalList:
        """Requests made in the last `hours`, each checked with GitHub now."""
        store = self._need_store()
        try:
            await store.require_schema()
            requests = await recent_requests(store, hours=hours)
            statuses = [await self._status(store, request) for request in requests]
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err
        counts: dict[str, int] = {}
        for status in statuses:
            counts[status.status] = counts.get(status.status, 0) + 1
        pending = [s for s in statuses if s.status == "pending"]
        summary = (
            f"{len(statuses)} request(s) in the last {hours} h: "
            + ", ".join(f"{n} {name}" for name, n in sorted(counts.items()))
            + "."
            if statuses
            else f"No approval requests in the last {hours} h."
        )
        if pending:
            summary += (
                " Waiting for Christopher: "
                + ", ".join(
                    f"{s.request_id} ({s.action} {s.target}, asked by {s.requested_by})"
                    for s in pending
                )
                + "."
            )
        return ApprovalList(requests=statuses, counts=counts, summary=summary)

    async def _status(self, store: Store, request: Request) -> ApprovalStatus:
        """Where one request stands, checked with GitHub now (never from a cache)."""
        request_id = request.request_id
        if request.run_id is None:
            status, detail, approver, url, requested, expires = (
                "invalid",
                "GitHub didn't return a run for this request.",
                None,
                request.url,
                None,
                None,
            )
        else:
            verdict = await self.verifier().verify(request.run_id, request.subject)
            status, detail, approver = verdict.status, verdict.detail, verdict.approver
            url, requested, expires = (
                verdict.url,
                verdict.requested_at,
                verdict.expires_at,
            )
            if status == "approved":
                spent = await used(store, request.run_id)
                if spent:
                    status = "used"
                    detail = (
                        f"{detail} Used by {spent['identity']} for {spent['tool']}."
                    )
        return ApprovalStatus(
            request_id=request_id,
            status=status,
            detail=detail,
            action=request.subject.action,
            target=request.subject.target,
            fingerprint=request.subject.fingerprint,
            approver=approver,
            url=url,
            requested_by=request.requested_by,
            requested_at=requested,
            expires_at=expires,
            branches=list(request.branches) if request.branches is not None else None,
        )

    async def _cancel_superseded(self, subject: Subject) -> int:
        """Older requests for this action and target can never be used (their
        fingerprint is no longer current), so stop them waiting for a click.
        Best effort: a run that just finished or can't be cancelled is left."""
        assert self.store is not None
        cancelled = 0
        for old in await superseded_requests(self.store, subject):
            try:
                run = await self.github.get_json(
                    f"/repos/{self.repo}/actions/runs/{old.run_id}"
                )
                if run.get("status") in ("waiting", "queued", "requested", "pending"):
                    await self.github.send(
                        "POST", f"/repos/{self.repo}/actions/runs/{old.run_id}/cancel"
                    )
                    cancelled += 1
            except OpsError:
                continue
        return cancelled
