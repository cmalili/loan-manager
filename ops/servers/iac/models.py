"""What the `iac` tools return. The SDK publishes these as output schemas.

Addresses, actions and harmless values only (D89): never the state, a secret,
or a value Terraform marks sensitive.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class AttributeDiff(BaseModel):
    name: str
    before: str | None = Field(description="Now; null when the value isn't shown")
    after: str | None = Field(
        description="As configured; null when the value isn't shown"
    )


class PlannedChange(BaseModel):
    address: str = Field(description="e.g. docker_container.grafana")
    action: str = Field(
        description="create, update (in place), replace, destroy, import or forget"
    )
    attributes: list[AttributeDiff]
    replaces_because: list[str] = Field(
        description="For a replacement: the attributes that force it"
    )


class PlanCounts(BaseModel):
    imported: int
    add: int
    change: int
    destroy: int


class PlatformPlan(BaseModel):
    plan: int | None = Field(
        description="The plan's number, or null when there is nothing to change"
    )
    target: str | None = Field(
        description="For request_approval: action apply, this target"
    )
    fingerprint: str | None = Field(
        description="First 40 characters of the saved plan file's SHA-256; the "
        "approval is bound to it"
    )
    commit: str = Field(description="The configuration's commit")
    counts: PlanCounts
    changes: list[PlannedChange]
    effects: list[str] = Field(description="What the apply interrupts")
    blockers: list[str] = Field(description="Why it can't be applied; empty if it can")
    notes: list[str]
    summary: str


class ApplyStarted(BaseModel):
    plan: int
    deployment_id: int = Field(description="The apply's record; it holds the lock")
    status: str
    message: str


class ApplyStep(BaseModel):
    name: str = Field(description="backup, apply or check")
    status: str
    detail: str
    started_at: str
    finished_at: str | None


class PlanStatus(BaseModel):
    plan: int
    status: str = Field(description="planned, applying, applied or failed")
    target: str
    fingerprint: str
    commit: str
    requested_by: str
    created_at: str
    problem: str | None = Field(
        description="Why it can't be approved or applied any more, or null"
    )
    deployment_id: int | None
    approval_run_id: int | None
    steps: list[ApplyStep]
    error: str | None
    summary: str


class DriftItem(BaseModel):
    resource: str
    what: str = Field(description="What differs, in words")
    cause: str = Field(
        description="by hand (changed outside Terraform), not applied (the "
        "configuration is newer than the last apply), or in GitHub"
    )
    attributes: list[AttributeDiff]
    fix: str


class ConfigDrift(BaseModel):
    config: str = Field(description="platform or governance")
    status: str = Field(description="in_sync, drift or unknown")
    items: list[DriftItem]
    notes: list[str]
    summary: str


class DriftReport(BaseModel):
    commit: str = Field(description="The configuration compared with")
    drift: bool
    platform: ConfigDrift | None
    governance: ConfigDrift | None
    summary: str


class StateResource(BaseModel):
    address: str
    protected: bool = Field(description="A data volume no plan may destroy")


class StateSummary(BaseModel):
    serial: int = Field(description="Goes up with every change to the state")
    terraform_version: str
    changed_at: str
    resources: list[StateResource]
    backups: int
    newest_backup: str | None
    last_plan: PlanStatus | None
    summary: str
