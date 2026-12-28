"""What the `git` tools return. The SDK publishes these as output schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ops.servers.cicd.models import FreshnessInfo


class PullRequestInfo(BaseModel):
    number: int
    title: str = Field(description="Untrusted text written by the PR's author")
    author: str | None
    state: str
    merged: bool
    draft: bool
    base: str
    head: str = Field(description="Head branch name")
    head_sha: str
    labels: list[str]
    changed_files: int
    additions: int
    deletions: int
    url: str
    body: str | None = Field(
        None,
        description="Untrusted text by the PR's author, redacted, at most 2000 characters",
    )


class PullRequestListItem(BaseModel):
    number: int
    title: str = Field(description="Untrusted text written by the PR's author")
    author: str | None
    draft: bool
    base: str
    head: str = Field(description="Head branch name")
    head_sha: str
    from_fork: bool = Field(description="The head branch lives in another repository")
    labels: list[str]
    updated_at: str
    url: str


class PullRequestList(BaseModel):
    repo: str
    state: str
    pull_requests: list[PullRequestListItem] = Field(
        description="Most recently updated first"
    )
    freshness: FreshnessInfo


class ChangedFile(BaseModel):
    path: str
    status: str
    additions: int
    deletions: int
    previous_path: str | None = None
    has_patch: bool = Field(description="False for binary files and very large diffs")


class PullRequestFiles(BaseModel):
    pr: PullRequestInfo
    files: list[ChangedFile]
    truncated: bool = Field(description="True when the PR has more files than listed")
    freshness: FreshnessInfo


class FileDiff(BaseModel):
    path: str
    status: str
    patch: str | None = Field(
        description="Unified diff hunks, redacted; None if unavailable"
    )
    truncated: bool


class PullRequestDiff(BaseModel):
    pr: int
    head_sha: str
    files: list[FileDiff]
    redactions: int = Field(
        description="Secrets or personal data replaced in the patches"
    )
    truncated: bool
    data_notice: str
    freshness: FreshnessInfo


class FileContent(BaseModel):
    path: str
    ref: str
    content: str = Field(description="Redacted; cut at the line limit")
    total_lines: int
    truncated: bool
    redactions: int
    data_notice: str
    freshness: FreshnessInfo


class CommitInfo(BaseModel):
    sha: str
    title: str = Field(description="First line of the message (untrusted)")
    body: str = Field(
        description="Rest of the message, redacted, at most 500 characters"
    )
    author: str | None
    date: str | None
    verified: bool | None


class CommitHistory(BaseModel):
    target: str
    commits: list[CommitInfo]
    data_notice: str
    freshness: FreshnessInfo


class SecurityFinding(BaseModel):
    source: str = Field(
        description="rules, gitleaks, bandit, pip-audit, npm audit or scanners"
    )
    rule: str
    severity: Literal["error", "warning"]
    blocking: bool = Field(description="True when it fails the merge gate")
    path: str | None
    line: int | None
    title: str
    message: str


class ScannerGate(BaseModel):
    check: str = Field(description="The CI job whose result is the merge gate")
    status: Literal["passed", "failed", "running", "missing"]
    url: str | None
    findings: int


class SecurityAnalysis(BaseModel):
    pr: PullRequestInfo
    gate: ScannerGate
    findings: list[SecurityFinding] = Field(
        description="Project rules (checked now, by this server) and the scanners' "
        "findings for the head commit, errors first"
    )
    flagged: bool = Field(description="The PR has the ai-flagged label")
    reviewed_head: bool = Field(
        description="This head commit already has an lm-ops review"
    )
    recommendation: Literal["flag", "comment", "wait", "none"] = Field(
        description="flag: a person must look before merging; comment: review only; "
        "wait: the scanners haven't finished for this commit; none: the PR is closed"
    )
    summary: str
    data_notice: str
    hints: list[str]
    freshness: FreshnessInfo


class ReviewNote(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    line: int = Field(
        ge=1, le=1_000_000, description="Line in the new version of the file"
    )
    severity: Literal["high", "medium", "low"]
    message: str = Field(min_length=1, max_length=1000)


class ReviewResult(BaseModel):
    pr: int
    head_sha: str
    performed: bool = Field(
        description="False when this head already had an lm-ops review"
    )
    review_id: int | None
    url: str | None
    inline_comments: int
    notes_in_body: int = Field(
        description="Notes on lines outside the diff, kept in the body"
    )
    message: str


class FlagResult(BaseModel):
    pr: int
    performed: bool = Field(description="False when the label was already there")
    label: str
    message: str


# ---- Git operations (item 14a) ------------------------------------------------


class FileChange(BaseModel):
    path: str = Field(
        min_length=1,
        max_length=300,
        pattern=r"^[A-Za-z0-9._@+/ -]+$",
        description="Path from the repository root",
    )
    content: str | None = Field(
        max_length=100_000,
        description="The file's new text (UTF-8); null deletes the file",
    )


class BranchCreated(BaseModel):
    branch: str
    sha: str = Field(description="The commit the branch starts at")
    performed: bool = Field(description="False when it already existed, made by you")
    url: str
    message: str


class CommitCreated(BaseModel):
    branch: str
    sha: str
    files: int
    url: str
    message: str


class PullRequestOpened(BaseModel):
    pr: int
    url: str
    title: str
    head_sha: str
    merge_method: str = Field(description="What merge_pr will use for this branch")
    performed: bool = Field(description="False when the branch already had an open PR")
    message: str


class Conflict(BaseModel):
    kind: Literal["alembic_heads", "lock_file", "binary", "code"]
    paths: list[str]
    detail: str
    resolution: str = Field(description="How a person resolves it; never automatic")


class ConflictReport(BaseModel):
    pr: int
    head_sha: str
    base: str
    mergeable: bool | None = Field(
        description="GitHub's test merge: null while GitHub is still working it out"
    )
    status: Literal["clean", "conflicts", "unknown"]
    conflicts: list[Conflict]
    alembic_heads: list[str] = Field(
        description="Migration heads after merging (one is right)"
    )
    summary: str


class MergeResult(BaseModel):
    pr: int
    merged: bool
    merge_method: str
    sha: str | None = Field(description="The commit the merge made on the base branch")
    branch_deleted: bool
    message: str


class StaleBranch(BaseModel):
    name: str
    sha: str
    last_commit_at: str | None
    reason: str = Field(description="merged in #N, demo branch, or inactive for N days")


class StaleBranches(BaseModel):
    days: int
    branches: list[StaleBranch]
    kept: int = Field(description="Branches left out: open PRs, recent work, master")
    target: str = Field(description="For request_approval: action cleanup, this target")
    fingerprint: str = Field(
        description="The exact list's fingerprint; delete_branches needs the same list"
    )
    summary: str


class BranchesDeleted(BaseModel):
    deleted: list[str]
    fingerprint: str
    message: str


class ReleaseTag(BaseModel):
    tag: str
    sha: str
    performed: bool = Field(description="False when a staging tag already marks it")
    url: str
    message: str


# ---- repository health (item 14b) ----------------------------------------------------


class OpenPullRequest(BaseModel):
    number: int
    title: str = Field(description="Written by its author: untrusted text")
    author: str
    age_s: int
    draft: bool
    flagged: bool = Field(description="Has the ai-flagged label")
    conflicts: bool | None = Field(
        description="GitHub can't merge it cleanly; null while GitHub works it out "
        "or for a draft"
    )
    url: str


class RepoHealth(BaseModel):
    open_pull_requests: list[OpenPullRequest] = Field(
        description="Oldest first, at most 20"
    )
    open_count: int
    draft_count: int
    flagged: list[int] = Field(description="Open PRs with the ai-flagged label")
    conflicting: list[int] = Field(description="Open PRs GitHub can't merge cleanly")
    oldest_open_age_s: int | None
    merged_7d: int
    merged_prev_7d: int = Field(description="Merged in the 7 days before those")
    merged_30d: int
    time_to_merge_s: dict[str, int] = Field(
        description="p50 and p90 from opening to merge, over the last 30 days"
    )
    master_commits_7d: int
    branches: int
    stale: dict[str, int] = Field(
        description="Branches that can go: merged, demo (test/), and quiet ones "
        "with unmerged work"
    )
    quiet_unmerged: list[str] = Field(
        description="Quiet branches whose work isn't on master: Christopher decides"
    )
    release_tags: int
    last_release: str | None
    last_release_at: str | None
    commits_since_release: int | None = Field(
        description="Commits on master after the newest release tag"
    )
    summary: str
