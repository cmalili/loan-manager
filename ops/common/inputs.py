"""Input types shared by the ops servers: schemas plus project rules (lesson:
"Input Validation"). The SDK publishes the constraints in each tool's schema and
rejects bad arguments before a tool runs."""

from typing import Annotated

from pydantic import AfterValidator, Field


def _check_branch(name: str) -> str:
    """The git check-ref-format rules that a character pattern can't express."""
    if (
        name.startswith(("/", "-", "."))
        or name.endswith(("/", ".", ".lock"))
        or ".." in name
        or "//" in name
        or "/." in name
    ):
        raise ValueError("not a valid git branch name")
    return name


BranchName = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        pattern=r"^[A-Za-z0-9._/-]+$",
        description="Branch name, e.g. master or chore/ci-pipeline",
    ),
    AfterValidator(_check_branch),
]
CommitSha = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-fA-F]{7,40}$", description="Commit SHA, 7 to 40 hex characters"
    ),
]
PrNumber = Annotated[int, Field(ge=1, le=1_000_000, description="Pull request number")]
RunId = Annotated[
    int,
    Field(
        ge=1,
        le=10**13,
        description="Run ID from get_pipeline_status (not the #number shown in GitHub)",
    ),
]
WorkflowFile = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9._-]{1,100}\.ya?ml$",
        description="Workflow file, e.g. ci.yml",
    ),
]
JobName = Annotated[
    str, Field(min_length=1, max_length=200, description="Job name as shown in the run")
]
Reason = Annotated[
    str,
    Field(
        min_length=3,
        max_length=300,
        description="Why, in a sentence; recorded in the audit log",
    ),
]
Note = Annotated[
    str,
    Field(
        min_length=1,
        max_length=2000,
        description="Your diagnosis, added to the issue as an AI-generated note "
        "(redacted; the first 500 characters are kept)",
    ),
]


def _check_path(path: str) -> str:
    if (
        path.startswith("/")
        or path.endswith("/")
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise ValueError("not a path inside the repository")
    return path


def _check_ref(ref: str) -> str:
    if len(ref) == 40 and all(c in "0123456789abcdef" for c in ref):
        return ref
    return _check_branch(ref)


RepoPath = Annotated[
    str,
    Field(
        min_length=1,
        max_length=300,
        pattern=r"^[A-Za-z0-9._@+/ -]+$",
        description="Path from the repository root, e.g. backend/app/main.py",
    ),
    AfterValidator(_check_path),
]
GitRef = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        pattern=r"^[A-Za-z0-9._/-]+$",
        description="Branch name or full commit SHA (default: the default branch)",
    ),
    AfterValidator(_check_ref),
]
HeadSha = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-f]{40}$",
        description="The PR's head commit, as analyze_pr_security reports it",
    ),
]
