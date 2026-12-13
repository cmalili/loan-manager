"""Why did a CI job fail? Rules that classify failed steps, with evidence and a next step.

Lesson: MCP Integration with CI/CD Platforms (automated failure analysis:
classify, gather evidence, then rerun or escalate). Rules come first: they are
cheap, predictable and testable. A step no rule recognises is "unknown"; the
incident agent may ask a model about it, but the server still applies the
retry budget of "unknown".

The categories and next steps are the table in docs/ops/design.md, section 4.2.
`max_reruns` is the retry budget per run: how many reruns this kind of failure
justifies before a person has to look.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Category:
    id: str
    title: str
    examples: str
    next_step: str
    max_reruns: int


_LIST = [
    Category(
        "lint_format",
        "Lint or format",
        "ruff, ESLint, Prettier",
        "Escalate with the exact lines; rerunning can't fix it.",
        0,
    ),
    Category(
        "unit_test",
        "Unit test",
        "python -m unittest failure",
        "Rerun to check for flakiness, at most 3 times. If the same tests fail again, "
        "it's a real failure: escalate.",
        3,
    ),
    Category(
        "integration_infra",
        "Integration: infrastructure",
        "Postgres service not reachable",
        "Rerun once; if it fails again, escalate.",
        1,
    ),
    Category(
        "integration",
        "Integration or database",
        "alembic upgrade, schema errors, failing API workflow",
        "Escalate: schema and integration errors need a person.",
        0,
    ),
    Category(
        "frontend_build",
        "Frontend type or build",
        "tsc, next build",
        "Escalate with the compiler errors.",
        0,
    ),
    Category(
        "dependency",
        "Dependency",
        "pip or npm install failures, pip-audit, npm audit",
        "Compare with the last green run and escalate naming the changed dependency.",
        0,
    ),
    Category(
        "docker_build",
        "Docker build",
        "image build",
        "Compare with the last green run, then escalate.",
        0,
    ),
    Category(
        "infrastructure",
        "Infrastructure",
        "lost runner, network, timeout, rate limit",
        "Rerun, at most 2 times; then escalate.",
        2,
    ),
    Category(
        "workflow",
        "Workflow file",
        "invalid workflow file, run that couldn't start",
        "Escalate: the workflow file needs a fix; rerunning can't help.",
        0,
    ),
    Category(
        "unknown",
        "Not recognised",
        "anything the rules don't match",
        "Diagnose it (the incident agent may ask a model); rerun at most once, otherwise escalate.",
        1,
    ),
]
CATEGORIES: dict[str, Category] = {category.id: category for category in _LIST}

_FLAGS = re.IGNORECASE | re.MULTILINE
_INFRA = re.compile(
    r"runner has received a shutdown signal|lost communication with the server|"
    r"The operation was canceled|exceeded the maximum execution time|ETIMEDOUT|ECONNRESET|"
    r"EAI_AGAIN|Temporary failure in name resolution|TLS handshake timeout|"
    r"503 Service Unavailable|502 Bad Gateway|API rate limit exceeded|No space left on device",
    _FLAGS,
)
_DEPENDENCY_COMMAND = re.compile(
    r"\bpip install\b|\bnpm (?:ci|install)\b|pip-audit|\bnpm audit\b", _FLAGS
)
_DEPENDENCY_TEXT = re.compile(
    r"No matching distribution found|Could not find a version that satisfies|ResolutionImpossible|"
    r"\bERESOLVE\b|requires the \S+ package|ModuleNotFoundError|No module named|npm ERR! (?:code|404)|"
    r"\d+ vulnerabilit(?:y|ies) \(",
    _FLAGS,
)
_LINT_COMMAND = re.compile(
    r"\bruff (?:check|format)\b|\beslint\b|\bprettier\b|npm run (?:lint|format)", _FLAGS
)
_FRONTEND_COMMAND = re.compile(
    r"npm run (?:typecheck|build)|\btsc\b|next build", _FLAGS
)
_FRONTEND_TEXT = re.compile(r"error TS\d+|Type error:|Failed to compile", _FLAGS)
_DOCKER = re.compile(
    r"\bdocker build\b|\bbuildx\b|failed to solve|Build \w+ image", _FLAGS
)
_INTEGRATION = re.compile(r"integration|alembic", _FLAGS)
_INTEGRATION_INFRA = re.compile(
    r"could not connect to server|Connection refused|connection timed out|"
    r"the database system is starting up|server closed the connection unexpectedly",
    _FLAGS,
)
_UNIT_COMMAND = re.compile(r"\bunittest\b|\bpytest\b|tests/unit", _FLAGS)
_UNIT_TEXT = re.compile(r"^(?:FAIL|ERROR): test|FAILED \((?:failures|errors)=", _FLAGS)
_FAILING_TEST = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)", re.MULTILINE)

# How strict a category is: the job takes the strictest of its failed steps.
_STRICTNESS = {category.id: category.max_reruns for category in _LIST}


@dataclass
class StepVerdict:
    step: str | None
    command: str
    category: str
    evidence: list[str] = field(default_factory=list)


def _evidence(
    errors: list[str],
    excerpt: list[str],
    pattern: re.Pattern[str] | None,
    limit: int = 3,
) -> list[str]:
    """The lines that decided the category; else the step's error annotations;
    else the last lines of its output."""
    if pattern is not None:
        hits = []
        for line in errors + excerpt:
            if pattern.search(line) and line.strip() not in hits:
                hits.append(line.strip())
        if hits:
            return hits[:limit]
    if errors:
        return [line.strip() for line in errors[:limit]]
    return [line.strip() for line in excerpt if line.strip()][-limit:]


def classify_step(job_name: str, step: dict[str, Any]) -> StepVerdict:
    """Category of one failed step (`step` as produced by logs.summarize)."""
    command = f"{step.get('step') or ''} {step['command']}"
    errors, excerpt = list(step.get("errors", [])), list(step.get("excerpt", []))
    text = "\n".join(errors + excerpt)

    def verdict(category: str, pattern: re.Pattern[str] | None = None) -> StepVerdict:
        return StepVerdict(
            step.get("step"),
            step["command"],
            category,
            _evidence(errors, excerpt, pattern),
        )

    if _INFRA.search(text):
        return verdict("infrastructure", _INFRA)
    if _DEPENDENCY_COMMAND.search(command) or _DEPENDENCY_TEXT.search(text):
        return verdict("dependency", _DEPENDENCY_TEXT)
    if _LINT_COMMAND.search(command):
        return verdict("lint_format", None)
    if _FRONTEND_COMMAND.search(command) or _FRONTEND_TEXT.search(text):
        return verdict("frontend_build", _FRONTEND_TEXT)
    if _DOCKER.search(command) or _DOCKER.search(text):
        return verdict("docker_build", _DOCKER)
    if _INTEGRATION.search(job_name) or _INTEGRATION.search(command):
        if _INTEGRATION_INFRA.search(text):
            return verdict("integration_infra", _INTEGRATION_INFRA)
        return verdict("integration", None)
    if _UNIT_COMMAND.search(command) or _UNIT_TEXT.search(text):
        return verdict("unit_test", _UNIT_TEXT)
    return verdict("unknown", None)


def failing_tests(steps: list[dict[str, Any]]) -> list[str]:
    """Names of failed unittest tests (Class.test_name) found in the steps' output."""
    names: list[str] = []
    for step in steps:
        for line in list(step.get("errors", [])) + list(step.get("excerpt", [])):
            match = _FAILING_TEST.match(line.strip())
            if match:
                test, where = match.groups()
                # Python 3.11+ prints "test_x (pkg.mod.Class.test_x)"; 3.10 "test_x (pkg.mod.Class)".
                name = where if where.endswith(f".{test}") else f"{where}.{test}"
                if name not in names:
                    names.append(name)
    return names


def job_category(job_conclusion: str | None, verdicts: list[StepVerdict]) -> str:
    """The job's category: infrastructure for a cancelled or timed-out job, else its strictest step."""
    if job_conclusion in ("cancelled", "timed_out"):
        return "infrastructure"
    if not verdicts:
        return "unknown"
    return min((v.category for v in verdicts), key=lambda c: _STRICTNESS[c])


def reruns_left(category: str, attempt: int, consistent_failure: bool) -> int:
    """Reruns still allowed for this failure, given the run's current attempt number."""
    if consistent_failure:
        return 0
    return max(0, CATEGORIES[category].max_reruns - (attempt - 1))


_DEPENDENCY_FILE = re.compile(
    r"(?:^|/)(?:requirements[\w.-]*\.(?:txt|in)|pyproject\.toml|package(?:-lock)?\.json|Dockerfile)$"
)


def dependency_changes(
    compare_files: list[dict[str, Any]], max_lines: int = 6
) -> list[dict[str, Any]]:
    """Dependency files changed between two commits, with their changed lines (lock files: name only)."""
    changes = []
    for item in compare_files:
        name = item.get("filename", "")
        if not _DEPENDENCY_FILE.search(name):
            continue
        lines: list[str] = []
        if not name.endswith("-lock.json"):
            for line in (item.get("patch") or "").splitlines():
                if line[:1] in "+-" and not line.startswith(("+++", "---")):
                    lines.append(line[:200])
        changes.append({"file": name, "changes": lines[:max_lines]})
    return changes
