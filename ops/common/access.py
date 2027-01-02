"""Enforce ops/policy.yaml on every MCP request (deny by default).

Lessons: Security and Access Control in MCP (role-based access, resource-level
permissions, contextual authorization) and MCP Server Design Patterns
("Security-Aware Discovery": a client sees only the tools, resources and
prompts its role may use).

- Before anything else, a call, resource read or prompt takes a token from the
  caller's bucket (ops/common/ratelimit.py, item 16b); none left: RATE_LIMITED.
- Lists (tools, resources, resource templates, prompts) are filtered by role.
- A tool call outside the role's grants gets a PERMISSION_DENIED error result,
  and the tool never runs. A refused resource read or prompt gets a JSON-RPC
  error (code FORBIDDEN) carrying the same structured error.
- The audit middleware, which wraps this one, records refusals as "refused".
- Writes (tools the server doesn't mark read-only) that the policy allows go
  through the write guard next (item 7): the freeze switch, then the hourly
  budgets. A refused write never runs.
- A grant marked `approval: required` (item 8) also needs Christopher's
  approval for the call's exact target: checked before the guard, used up
  after it, so a frozen or over-budget call keeps its approval.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.shared.exceptions import MCPError

from ops.common import approvals, errors
from ops.common.auth import current_identity
from ops.common.errors import ErrorCode, OpsError
from ops.common.guard import WriteGuard
from ops.common.policy import Decision, Facts, Policy
from ops.common.server import error_result

FORBIDDEN = -32003  # JSON-RPC server-defined error: refused by policy
LIMITED = -32004  # refused for now: too many calls (item 16b)

# What takes a token from the caller's bucket, and the parameter that names it.
_COUNTED = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}


def _get(item: Any, attr: str, key: str) -> Any:
    """A field of a list entry; the SDK hands middleware serialized dicts or models."""
    return item.get(key) if isinstance(item, dict) else getattr(item, attr, None)


def _read_only(tool: Any) -> bool:
    annotations = _get(tool, "annotations", "annotations")
    if annotations is None:
        return False
    return bool(_get(annotations, "read_only_hint", "readOnlyHint"))


def _filtered(result: Any, attr: str, key: str, keep: Callable[[Any], bool]) -> Any:
    items = _get(result, attr, key) or []
    kept = [item for item in items if keep(item)]
    if isinstance(result, dict):
        return {**result, key: kept}
    return result.model_copy(update={attr: kept})


class AccessMiddleware:
    def __init__(
        self,
        server: str,
        policy: Callable[[], Policy],
        *,
        read_only: Callable[[str], Awaitable[bool]],
        facts: Facts | None = None,
        identity: Callable[[], str | None] = current_identity,
        guard: WriteGuard | None = None,
        approvals: Any = None,  # ops.common.approvals.ApprovalGate
    ) -> None:
        self._server = server
        self._policy = policy
        self._read_only = read_only
        self._facts = facts
        self._identity = identity
        self._guard = guard
        self._approvals = approvals

    def _refusal(
        self, who: str | None, decision: Decision, action: str, policy: Policy
    ) -> OpsError:
        return OpsError(
            ErrorCode.PERMISSION_DENIED,
            f"{who or 'This caller'} (role {decision.role or 'none'}) may not {action} "
            f"on {self._server}: {decision.reason}.",
            context={
                "identity": who,
                "role": decision.role,
                "policy_version": policy.version,
            },
        )

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        method = ctx.method
        params = dict(ctx.params or {})
        policy = self._policy()
        who = self._identity()
        server = self._server

        if method in _COUNTED and self._guard is not None and self._guard.limiter:
            target = str(params.get(_COUNTED[method], ""))
            refusal = await self._guard.limiter.check(who, target)
            if refusal is not None:
                if method == "tools/call":
                    return error_result(refusal)
                raise MCPError(code=LIMITED, message=refusal.to_json())

        if method == "tools/call":
            name = str(params.get("name", ""))
            # Each call starts with no approval used (ops/common/approvals.py).
            approvals.APPROVED.set(None)
            read_only = await self._read_only(name)
            decision = await policy.decide(
                who,
                server,
                "tools",
                name,
                read_only=read_only,
                facts=self._facts,
            )
            if not decision.allowed:
                return error_result(
                    self._refusal(who, decision, f"call {name}", policy)
                )
            approval_run = None
            if decision.needs_approval:
                if self._approvals is None:
                    return error_result(
                        OpsError(
                            ErrorCode.APPROVAL_REQUIRED,
                            f"{name} needs an approval, and this server can't check approvals.",
                        )
                    )
                arguments = params.get("arguments") or {}
                refusal, approval_run = await self._approvals.check(
                    who, name, arguments if isinstance(arguments, dict) else {}
                )
                if refusal is not None:
                    return error_result(refusal)
            if not read_only and self._guard is not None:
                refusal = await self._guard.check(who, name)
                if refusal is not None:
                    return error_result(refusal)
            if approval_run is not None:
                refusal = await self._approvals.consume(
                    approval_run, who, name, errors.correlation_id.get()
                )
                if refusal is not None:
                    return error_result(refusal)
            return await call_next(ctx)

        if method in ("resources/read", "prompts/get"):
            kind, key = (
                ("resources", "uri")
                if method == "resources/read"
                else ("prompts", "name")
            )
            target = str(params.get(key, ""))
            decision = await policy.decide(who, server, kind, target, facts=self._facts)
            if not decision.allowed:
                error = self._refusal(
                    who,
                    decision,
                    f"read {target}" if kind == "resources" else f"use {target}",
                    policy,
                )
                raise MCPError(code=FORBIDDEN, message=error.to_json())
            return await call_next(ctx)

        result = await call_next(ctx)
        if method == "tools/list":
            return _filtered(
                result,
                "tools",
                "tools",
                lambda t: policy.visible(
                    who,
                    server,
                    "tools",
                    _get(t, "name", "name"),
                    read_only=_read_only(t),
                ),
            )
        if method == "resources/list":
            return _filtered(
                result,
                "resources",
                "resources",
                lambda r: policy.visible(
                    who, server, "resources", str(_get(r, "uri", "uri"))
                ),
            )
        if method == "resources/templates/list":
            return _filtered(
                result,
                "resource_templates",
                "resourceTemplates",
                lambda t: policy.visible(
                    who, server, "resources", _get(t, "uri_template", "uriTemplate")
                ),
            )
        if method == "prompts/list":
            return _filtered(
                result,
                "prompts",
                "prompts",
                lambda p: policy.visible(
                    who, server, "prompts", _get(p, "name", "name")
                ),
            )
        return result
