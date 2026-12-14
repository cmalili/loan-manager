"""Event types, who may publish them, and how GitHub activity becomes events.

Design section 8. Each type has a priority (pipeline failures and incidents
first, then deploys, then reviews, then maintenance), the handler the
dispatcher starts for it, and the sources allowed to publish it. A source
outside that list is refused: no agent can publish GitHub's events.

Keys say what an event is about (`pr:11:<head sha>`, `run:<id>:<attempt>`),
so the same fact seen by a webhook and by the poller is one event.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

WEBHOOK = "webhook"
POLLER = "poller"
TIMER = "timer"


@dataclass(frozen=True)
class EventType:
    name: str
    priority: int  # 1 is handled first
    handler: str | None  # a dispatcher handler; None: nothing handles it yet
    sources: frozenset[str]
    later: str = ""  # for types without a handler: the item that adds one


TYPES: dict[str, EventType] = {
    t.name: t
    for t in (
        EventType("run_failed", 1, "incident-agent", frozenset({WEBHOOK, POLLER})),
        EventType(
            "master_green",
            2,
            None,
            frozenset({WEBHOOK, POLLER}),
            later="the deployment agent (item 10)",
        ),
        EventType("pr_opened", 3, "review-agent", frozenset({WEBHOOK, POLLER})),
        EventType("pr_updated", 3, "review-agent", frozenset({WEBHOOK, POLLER})),
        EventType("poll_github", 4, "poller", frozenset({TIMER})),
    )
}
# Later items add alert_changed and incident_opened/updated (12, 13),
# rollback_requested (13, published by the incident agent only) and
# approval_decided (8).

FAILED = frozenset({"failure", "timed_out", "startup_failure"})
DEFAULT_WORKFLOWS = (".github/workflows/ci.yml",)
_SHA = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class NewEvent:
    type: str
    key: str
    source: str
    payload: dict[str, Any] = field(default_factory=dict)

    def correlation_id(self) -> str:
        """One ID for the event, its agent run, the servers' audit lines."""
        return f"ev-{self.type.replace('_', '-')}-{uuid.uuid4().hex[:10]}"


def pr_event(
    number: int, head_sha: str, *, opened: bool, source: str, **facts: Any
) -> NewEvent:
    return NewEvent(
        "pr_opened" if opened else "pr_updated",
        f"pr:{number}:{head_sha}",
        source,
        {"pr": number, "head_sha": head_sha, **facts},
    )


def run_events(
    run: Mapping[str, Any],
    *,
    source: str,
    workflows: Iterable[str],
    default_branch: str,
) -> list[NewEvent]:
    """A finished run of a watched workflow: run_failed, or master_green.

    `run` has the fields both GitHub's webhook and list_workflow_runs carry:
    id, attempt, workflow_file, event, branch, head_sha, conclusion, from_fork.
    Runs from forks are ignored, and so are runs whose origin is unknown: the
    incident agent works on this repo's branches, and forks' pull requests get
    the review agent instead.
    """
    if (
        run.get("workflow_file") not in set(workflows)
        or run.get("from_fork") is not False
    ):
        return []
    facts = {
        "run_id": int(run["id"]),
        "attempt": int(run.get("attempt") or 1),
        "workflow_file": run["workflow_file"],
        "branch": run.get("branch"),
        "head_sha": run.get("head_sha"),
        "conclusion": run.get("conclusion"),
        "event": run.get("event"),
    }
    if run.get("conclusion") in FAILED:
        key = f"run:{facts['run_id']}:{facts['attempt']}"
        return [NewEvent("run_failed", key, source, facts)]
    if (
        run.get("conclusion") == "success"
        and run.get("branch") == default_branch
        and run.get("event") == "push"
        and _SHA.match(str(run.get("head_sha") or ""))
    ):
        return [NewEvent("master_green", f"master:{run['head_sha']}", source, facts)]
    return []


def from_github(
    event: str,
    payload: Mapping[str, Any],
    *,
    repo: str,
    workflows: Iterable[str] = DEFAULT_WORKFLOWS,
    default_branch: str = "master",
) -> list[NewEvent]:
    """The events one GitHub delivery stands for (often none)."""
    if (payload.get("repository") or {}).get("full_name") != repo:
        return []
    if event == "pull_request":
        action = payload.get("action")
        pr = payload.get("pull_request") or {}
        if pr.get("draft") or pr.get("state") != "open":
            return []
        if action not in ("opened", "reopened", "ready_for_review", "synchronize"):
            return []
        head = pr.get("head") or {}
        if not _SHA.match(str(head.get("sha") or "")):
            return []
        return [
            pr_event(
                int(pr["number"]),
                head["sha"],
                opened=action != "synchronize",
                source=WEBHOOK,
                action=action,
                from_fork=(head.get("repo") or {}).get("full_name") != repo,
            )
        ]
    if event == "workflow_run" and payload.get("action") == "completed":
        run = payload.get("workflow_run") or {}
        return run_events(
            {
                "id": run.get("id"),
                "attempt": run.get("run_attempt"),
                "workflow_file": run.get("path"),
                "event": run.get("event"),
                "branch": run.get("head_branch"),
                "head_sha": run.get("head_sha"),
                "conclusion": run.get("conclusion"),
                "from_fork": (run.get("head_repository") or {}).get("full_name")
                != repo,
            },
            source=WEBHOOK,
            workflows=workflows,
            default_branch=default_branch,
        )
    return []
