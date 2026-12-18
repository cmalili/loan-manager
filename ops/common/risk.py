"""How risky a change is: the score that decides whether it needs an approval.

Design section 5.4 (Approvals). Each kind of change counts once:

| Factor    | Weight | Files                                                         |
|-----------|--------|---------------------------------------------------------------|
| migration | 4      | backend/alembic/versions/                                     |
| auth      | 3      | core/security.py, api/dependencies.py and the other auth code |
| money     | 3      | anything else under backend/app/services/, models/, schemas/  |
| ci        | 3      | .github/workflows/, .github/actions/                          |
| policy    | 3      | ops/policy.yaml                                               |
| terraform | 3      | infra/terraform/                                              |
| size      | 1      | more than 20 files or more than 500 changed lines             |

Money covers whole folders on purpose (design D32): new money logic arrives in
new files, which a list of names would miss.

A deploy or a merge scoring the policy's `approvals.risk_threshold` (3) or
more waits for Christopher. The CI state is reported beside the score but
doesn't change it: deploys require green CI anyway.

Lesson: Approval Workflows and Human-AI Collaboration (risk-based approval
routing, so a handful of changes a week need a person, not every one).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

LARGE_FILES = 20
LARGE_LINES = 500

_AUTH_FILES = (
    "backend/app/core/security.py",
    "backend/app/api/dependencies.py",
    "backend/app/api/routes/auth.py",
    "backend/app/services/auth.py",
    "backend/app/schemas/auth.py",
    "backend/app/models/user.py",
)
# (factor, weight, what it means, path prefixes or exact paths)
FACTORS: tuple[tuple[str, int, str, tuple[str, ...]], ...] = (
    ("migration", 4, "changes the database schema", ("backend/alembic/versions/",)),
    ("auth", 3, "changes sign-in or permissions", _AUTH_FILES),
    (
        "money",
        3,
        "changes loan, payment, fee or audit logic",
        ("backend/app/services/", "backend/app/models/", "backend/app/schemas/"),
    ),
    (
        "ci",
        3,
        "changes CI or its merge gate",
        (".github/workflows/", ".github/actions/"),
    ),
    ("policy", 3, "changes who may do what", ("ops/policy.yaml",)),
    ("terraform", 3, "changes infrastructure as code", ("infra/terraform/",)),
)


@dataclass(frozen=True)
class ChangedFile:
    path: str
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class Factor:
    name: str
    weight: int
    reason: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class Risk:
    score: int
    level: str  # low, medium, high
    needs_approval: bool
    threshold: int
    factors: tuple[Factor, ...] = field(default_factory=tuple)
    files_changed: int = 0
    lines_changed: int = 0


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in patterns)


def level(score: int) -> str:
    return "high" if score >= 6 else "medium" if score >= 3 else "low"


def assess(files: Iterable[ChangedFile], *, threshold: int = 3) -> Risk:
    files = list(files)
    found: list[Factor] = []
    claimed: set[str] = set()
    for name, weight, reason, patterns in FACTORS:
        hits = tuple(
            sorted(
                f.path
                for f in files
                if _matches(f.path, patterns) and f.path not in claimed
            )
        )
        if hits:
            found.append(Factor(name, weight, reason, hits[:10]))
            # Auth files under services/ or schemas/ count as auth, not money too.
            claimed.update(hits)
    lines = sum(f.additions + f.deletions for f in files)
    if len(files) > LARGE_FILES or lines > LARGE_LINES:
        found.append(
            Factor(
                "size",
                1,
                f"{len(files)} files and {lines} changed lines "
                f"(large: over {LARGE_FILES} files or {LARGE_LINES} lines)",
                (),
            )
        )
    score = sum(f.weight for f in found)
    return Risk(
        score=score,
        level=level(score),
        needs_approval=score >= threshold,
        threshold=threshold,
        factors=tuple(found),
        files_changed=len(files),
        lines_changed=lines,
    )
