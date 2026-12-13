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
