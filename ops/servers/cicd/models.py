"""What the `cicd` tools return. The SDK publishes these as output schemas.

Lesson: "Resource Metadata" (give agents status, relationships and next steps
so they can decide what to do) and "Hierarchical Discovery" (workflow, then
run, then job, then step).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class FreshnessInfo(BaseModel):
    source: Literal["live", "cache", "stale"] = Field(
        description="live: fetched now; cache: within its time-to-live; "
        "stale: GitHub is failing and this is the last good answer"
    )
    as_of: str
    age_s: int
    note: str | None = None


class JobSummary(BaseModel):
    id: int
    name: str
    status: str
    conclusion: str | None
    duration_s: int | None
    failed_steps: list[str]
    url: str


class RunSummary(BaseModel):
    id: int = Field(description="Run ID; pass it to get_run_logs and list_artifacts")
    number: int = Field(description="Run number shown in GitHub (#1, #2, ...)")
    attempt: int
    workflow: str
    event: str
    branch: str | None
    commit: str = Field(description="Short commit SHA")
    commit_sha: str
    title: str
    status: str
    conclusion: str | None
    created_at: str
    duration_s: int | None
    url: str
    jobs: list[JobSummary] | None = None
    workflow_file: str | None = Field(
        None, description="The workflow's file, such as .github/workflows/ci.yml"
    )
    updated_at: str | None = None
    from_fork: bool | None = Field(
        None, description="The commit came from another repository (a fork's PR)"
    )


class WorkflowRuns(BaseModel):
    repo: str
    runs: list[RunSummary] = Field(description="Newest first, without jobs")
    freshness: FreshnessInfo


class Target(BaseModel):
    kind: Literal["branch", "pr", "commit"]
    value: str
    head_sha: str | None = None
    pr_state: str | None = None
    merged: bool | None = None
    merge_commit_sha: str | None = None


class PipelineStatus(BaseModel):
    repo: str
    target: Target
    summary: str
    runs: list[RunSummary]
    hints: list[str] = Field(description="Suggested next calls")
    freshness: FreshnessInfo


class LogStep(BaseModel):
    step: str | None = Field(
        description="Step name from the workflow, when it can be matched"
    )
    command: str
    exit_code: int | None
    errors: list[str] = Field(description="Error annotations the step printed")
    excerpt: list[str] = Field(description="Last lines of the step's output")
    excerpt_truncated: bool


class JobLogs(BaseModel):
    id: int
    name: str
    conclusion: str | None
    url: str
    failed_steps: list[str]
    steps: list[LogStep]
    total_log_lines: int
    redactions: int = Field(
        0, description="Secrets or personal data replaced in this job's excerpts"
    )


class RunLogs(BaseModel):
    run: RunSummary
    jobs: list[JobLogs]
    data_notice: str
    hints: list[str]
    freshness: FreshnessInfo


class ActionsArtifact(BaseModel):
    id: int
    name: str
    size_bytes: int
    expired: bool
    created_at: str | None
    expires_at: str | None
    run_id: int


class ImageRef(BaseModel):
    image: str
    tag: str
    published: bool | None = Field(
        description="None when the registry couldn't be checked; see error"
    )
    digest: str | None
    pull_command: str | None
    error: str | None = None


class Artifacts(BaseModel):
    repo: str
    commit_sha: str
    run: RunSummary | None
    actions_artifacts: list[ActionsArtifact]
    images: list[ImageRef]
    note: str
    freshness: FreshnessInfo


class FailedJob(BaseModel):
    id: int | None = Field(
        description="Job ID; None for a run that failed before any job started"
    )
    name: str
    conclusion: str | None
    url: str | None
    category: str = Field(
        description="Category ID from the failure table, e.g. unit_test"
    )
    category_title: str
    step: str | None = Field(description="The failed step that decided the category")
    evidence: list[str] = Field(
        description="At most 3 redacted log lines behind the category"
    )
    failing_tests: list[str] = Field(
        description="Failed unittest tests, as Class.test_name"
    )
    consistent_failure: bool = Field(
        description="The same tests also failed in the previous attempt, so it isn't flaky"
    )
    next_step: str
    max_reruns: int = Field(
        description="Reruns this kind of failure justifies, per run"
    )
    reruns_left: int


class DependencyChange(BaseModel):
    file: str
    changes: list[str] = Field(
        description="Changed lines (redacted); empty for lock files"
    )


class FailureAnalysis(BaseModel):
    run: RunSummary
    recommendation: Literal["rerun", "escalate", "none", "wait"] = Field(
        description="rerun: every failed job has reruns left; escalate: a person must "
        "look; none: nothing failed; wait: the run hasn't finished"
    )
    summary: str
    jobs: list[FailedJob]
    compared_with: str | None = Field(
        None,
        description="Commit of the last green run used for the dependency comparison",
    )
    dependency_changes: list[DependencyChange] = []
    data_notice: str
    hints: list[str]
    freshness: FreshnessInfo


class ActionResult(BaseModel):
    action: str
    run_id: int
    performed: bool = Field(
        description="False when there was nothing to do (already requested or already finished)"
    )
    message: str
    run: RunSummary = Field(description="The run as it was just before the action")


class TriggeredRun(BaseModel):
    performed: bool = Field(
        description="False when the commit already had a run of this workflow (one run per commit)"
    )
    branch: str
    commit_sha: str
    workflow: str
    run_id: int | None
    run_url: str | None
    message: str


class Escalation(BaseModel):
    run_id: int
    performed: bool = Field(
        description="False when this run attempt was already escalated"
    )
    created: bool = Field(
        description="True: opened a new issue. False: added to the open issue for this branch"
    )
    issue_number: int
    issue_url: str
    message: str


# ---- approvals (item 8) ---------------------------------------------------------


class RiskFactorInfo(BaseModel):
    name: str = Field(
        description="migration, money, auth, ci, policy, terraform or size"
    )
    weight: int
    reason: str
    files: list[str] = Field(description="Up to 10 of the files behind it")


class RiskAssessment(BaseModel):
    target: str = Field(description="pr:<number> or the commit")
    head_sha: str
    score: int
    level: str = Field(description="low (0-2), medium (3-5) or high (6+)")
    threshold: int = Field(
        description="Deploys and merges scoring this or more need an approval"
    )
    needs_approval: bool
    factors: list[RiskFactorInfo]
    files_changed: int
    lines_changed: int
    ci_state: str = Field(
        description="The commit's ci.yml result: success, failure, running or none"
    )
    summary: str


class ApprovalRequestResult(BaseModel):
    performed: bool = Field(description="False when an open request already covers it")
    request_id: str
    status: str = Field(description="pending, approved, rejected, expired or invalid")
    action: str
    target: str
    fingerprint: str = Field(
        description="What the approval is bound to; a change voids it"
    )
    url: str | None = Field(
        description="Where Christopher approves (Review deployments)"
    )
    risk: RiskAssessment | None
    expires_at: str | None
    message: str


class ApprovalStatus(BaseModel):
    request_id: str
    status: str = Field(
        description="approved, pending, rejected, expired, invalid, or used (approved and spent)"
    )
    detail: str
    action: str
    target: str
    fingerprint: str
    approver: str | None
    url: str | None
    requested_by: str
    requested_at: str | None
    expires_at: str | None
    branches: list[str] | None = Field(
        default=None,
        description="For a cleanup: the branches Christopher was asked about (item 14b)",
    )


class ApprovalList(BaseModel):
    requests: list[ApprovalStatus] = Field(description="Newest first")
    counts: dict[str, int] = Field(description="Requests by status")
    summary: str


class AuditNote(BaseModel):
    recorded: bool
    correlation_id: str | None
    message: str


# ---- CI metrics (item 11b) ------------------------------------------------


class CiWindow(BaseModel):
    window: Literal["7d", "prev_7d"] = Field(
        description="7d: runs created in the last 7 days; prev_7d: the 7 days before"
    )
    branch: Literal["master", "branches"] = Field(
        description="master, or every other branch (test/ branches are left out)"
    )
    succeeded: int = Field(description="Attempts that passed; every attempt counts")
    failed: int
    cancelled: int
    success_ratio: float | None = Field(
        description="succeeded / (succeeded + failed); None without finished runs"
    )
    duration_p50_s: float | None = Field(description="Median run time, seconds")
    duration_p95_s: float | None


class CiQueue(BaseModel):
    window: Literal["7d"] = "7d"
    jobs: int = Field(description="How many jobs the times come from")
    p50_s: float | None = Field(
        description="Median time a job waited for a runner, seconds"
    )
    p95_s: float | None


class CiJob(BaseModel):
    name: str
    succeeded: int
    failed: int
    duration_p50_s: float | None
    duration_p95_s: float | None


class MasterRun(BaseModel):
    id: int
    number: int
    attempt: int
    sha: str
    committed_at: str | None = Field(description="The commit's own timestamp")
    created_at: str = Field(description="When the run started: the push to master")
    finished_at: str | None
    conclusion: str | None


class MasterState(BaseModel):
    red: bool | None = Field(
        description="Whether the newest finished run on master failed; None without runs"
    )
    red_since: str | None = Field(
        description="When master turned red: the end of the first failed run after the last success"
    )
    red_since_exact: bool = Field(
        description="False when no successful run is in the 30 days looked at: red for longer"
    )
    last_success_at: str | None
    latest_run: MasterRun | None


class CiMetrics(BaseModel):
    repo: str
    workflow: str
    generated_at: str
    summary: str
    master: MasterState
    windows: list[CiWindow] = Field(
        description="7d and prev_7d, for master and for other branches"
    )
    queue: CiQueue
    jobs: list[CiJob] = Field(description="Each job of the last 7 days' runs")
    master_runs: list[MasterRun] = Field(
        description="Finished runs on master in the last 30 days, newest first (for lead time)"
    )
    runs_examined: int
    attempts_counted: int
    excluded_runs: int = Field(description="Runs on test/ branches, left out")
    missing_details: int = Field(
        description="Earlier attempts or job lists GitHub didn't return; left out"
    )
    truncated: bool = Field(
        description="GitHub had more runs than the tool reads (1,000 in 14 days)"
    )
    freshness: FreshnessInfo
