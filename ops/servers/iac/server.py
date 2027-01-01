"""The `iac` MCP server (item 15a, docs/ops/iac-server.md).

Lesson: Infrastructure as Code with MCP Integration. Agents plan; Christopher
approves; the server applies exactly what he approved.

Reads: plan_changes (saves a plan file, changes nothing else), check_drift,
get_plan_status, get_state_summary. Write: apply_changes, always with
Christopher's approval of the saved plan's hash (D88).

No tool takes Terraform code, a folder, a variable or a flag, and none applies
`governance`: the rules that hold the agents are Christopher's alone (D9).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from mcp.server.auth.settings import AuthSettings
from mcp_types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from ops import VERSION
from ops.common import errors
from ops.common.access import AccessMiddleware
from ops.common.approvals import ApprovalGate, ApprovalVerifier, Subject, approved_run
from ops.common.audit import AuditLog, AuditMiddleware, SecurityMonitor
from ops.common.auth import KeyVerifier, current_identity
from ops.common.errors import ErrorCode, OpsError
from ops.common.guard import WriteGuard
from ops.common.inputs import Reason
from ops.common.policy import Policy
from ops.common.server import OpsMCPServer
from ops.servers.iac.models import (
    ApplyStarted,
    DriftReport,
    PlanStatus,
    PlatformPlan,
    StateSummary,
)
from ops.servers.iac.service import IacService

INSTRUCTIONS = """\
Terraform for Loan Manager's ops layer: the `platform` configuration (the
databases, networks, volumes and monitoring containers under lmops's rootless
Docker) and a read-only comparison of `governance` (the GitHub settings that
hold the agents in). check_drift says whether what is really there matches the
configuration. To change the platform: plan_changes, then request_approval on
the cicd server (action apply, the plan's target), tell the user, and stop.
Once Christopher has approved, apply_changes applies exactly that saved plan,
once; follow it with get_plan_status. A plan with blockers can't be approved.
Governance is never applied here: report its drift to Christopher."""

_READ_ONLY = {"read_only_hint": True, "idempotent_hint": True, "open_world_hint": True}
_WRITE = {
    "read_only_hint": False,
    "destructive_hint": True,
    "idempotent_hint": False,
    "open_world_hint": True,
}
PlanNumber = Annotated[
    int, Field(ge=1, le=10**9, description="The plan's number, from plan_changes")
]


def make_gate(service: IacService, policy: Callable[[], Policy]) -> ApprovalGate:
    def verifier() -> ApprovalVerifier:
        return ApprovalVerifier(
            service.github,
            repo=service.repo,
            app_slug=service.settings.approval_app_slug,
            default_branch=service.settings.default_branch,
            settings=policy().approvals,
        )

    async def subject(tool: str, arguments: dict[str, Any]) -> Subject:
        number = arguments.get("plan")
        if tool != "apply_changes":
            raise OpsError(
                ErrorCode.APPROVAL_REQUIRED,
                f"{tool} needs an approval, and there's no rule for it.",
            )
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise OpsError(ErrorCode.INVALID_INPUT, "plan is the plan's number.")
        # Hashes the plan file now. A plan that can't be applied is refused
        # here, before Christopher's approval is used up.
        plan = await service.check_apply(number)
        return Subject("apply", plan.target, plan.fingerprint)

    return ApprovalGate(
        store=service.store,
        verifier=verifier,
        subject_for=subject,
        hours=lambda: policy().approvals.expire_hours,
    )


def build_server(
    service: IacService,
    *,
    verifier: KeyVerifier | None = None,
    audit: AuditLog | None = None,
    policy: Callable[[], Policy] | None = None,
    monitor: SecurityMonitor | None = None,
    identity: Callable[[], str | None] | None = None,
    guard: WriteGuard | None = None,
    base_url: str = "http://127.0.0.1:18105",
) -> OpsMCPServer:
    read_only_tools: dict[str, bool] = {}

    async def read_only(name: str) -> bool:
        if not read_only_tools:
            for tool in await server.list_tools():
                hint = tool.annotations.read_only_hint if tool.annotations else False
                read_only_tools[tool.name] = bool(hint)
        return read_only_tools.get(name, False)

    caller = identity or current_identity
    who: dict[str, Any] = {"identity": identity} if identity else {}
    middleware: list[Any] = []
    if audit is not None:
        middleware.append(AuditMiddleware(audit, policy=policy, monitor=monitor, **who))
    if policy is not None:
        middleware.append(
            AccessMiddleware(
                "iac",
                policy,
                read_only=read_only,
                facts={"freeze_off": guard.freeze_off} if guard is not None else {},
                guard=guard,
                approvals=make_gate(service, policy),
                **who,
            )
        )

    server = OpsMCPServer(
        name="lm-ops-iac",
        title="Loan Manager infrastructure as code",
        version=VERSION,
        instructions=INSTRUCTIONS,
        token_verifier=verifier,
        auth=AuthSettings(issuer_url=base_url, resource_server_url=None)
        if verifier
        else None,
        middleware=middleware or None,
    )

    @server.tool(
        title="Plan platform changes",
        annotations=ToolAnnotations(title="Plan platform changes", **_READ_ONLY),
    )
    async def plan_changes() -> PlatformPlan:
        """What Terraform would do to make the platform match its configuration.

        Plans the configuration in this machine's checkout, saves the plan and
        gives it a number and a fingerprint. Changes nothing. Lists each
        resource and what differs, what the apply would interrupt, and
        blockers (uncommitted files, a commit that isn't on master, newer
        files on master, a data volume that would be destroyed). Takes 10 to 30
        seconds.
        """
        return await service.plan(
            requested_by=caller() or "anonymous",
            correlation_id=errors.correlation_id.get(),
        )

    @server.tool(
        title="Apply an approved plan",
        annotations=ToolAnnotations(title="Apply an approved plan", **_WRITE),
    )
    async def apply_changes(plan: PlanNumber, reason: Reason) -> ApplyStarted:
        """Apply one saved platform plan. Always needs Christopher's approval of that plan.

        Ask with request_approval on cicd (action apply, target
        platform:<plan>). The server hashes the saved file again and applies
        it only if Christopher approved that hash, in the last 24 hours, once.
        Refused while a deployment runs, or if the configuration changed since.
        Runs in the background: backs the state up, applies, then plans again
        to check. Follow it with get_plan_status.
        """
        found = await service.check_apply(plan)
        approval = approved_run(Subject("apply", found.target, found.fingerprint))
        if approval is None:
            # A grant without `approval: required` must not be a way around it.
            raise OpsError(
                ErrorCode.APPROVAL_REQUIRED,
                f"Plan {plan} needs Christopher's approval for {found.fingerprint[:12]}.",
            )
        return await service.start_apply(
            plan,
            requested_by=caller() or "anonymous",
            correlation_id=errors.correlation_id.get(),
            approval_run_id=approval,
        )

    @server.tool(
        title="Plan status",
        annotations=ToolAnnotations(title="Plan status", **_READ_ONLY),
    )
    async def get_plan_status(
        plan: Annotated[
            int | None,
            Field(
                ge=1, le=10**9, description="The plan's number; the newest if left out"
            ),
        ] = None,
    ) -> PlanStatus:
        """Where a saved plan stands: planned, applying, applied or failed, with the apply's steps."""
        return await service.status(plan)

    @server.tool(
        title="Check for drift",
        annotations=ToolAnnotations(title="Check for drift", **_READ_ONLY),
    )
    async def check_drift(
        config: Annotated[
            Literal["platform", "governance", "both"],
            Field(
                description="platform (containers, networks, volumes), governance "
                "(the merge gate and the approval environment in GitHub) or both"
            ),
        ] = "both",
    ) -> DriftReport:
        """Compare what is really there with the configuration. Changes nothing.

        Each difference says what it is, whether someone changed it by hand or
        the configuration just isn't applied yet, and how to fix it. A
        comparison that fails is `unknown`, never in sync. Takes 10 to 30
        seconds.
        """
        return await service.drift(config)

    @server.tool(
        title="State summary",
        annotations=ToolAnnotations(title="State summary", **_READ_ONLY),
    )
    async def get_state_summary() -> StateSummary:
        """The resources Terraform manages (addresses only, no values), which are protected, the state's backups and the newest plan."""
        return await service.state()

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "server": "iac", "version": VERSION})

    return server
