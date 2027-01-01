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

from ops.common.approvals import parse_title

WEBHOOK = "webhook"
POLLER = "poller"
TIMER = "timer"
# The monitoring server, after it opened an incident (item 12).
SERVER_MONITORING = "server:monitoring"
SERVER_CONTAINERS = "server:containers"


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
        EventType("master_green", 2, "deployment-agent", frozenset({WEBHOOK, POLLER})),
        # An approval run finished: Christopher approved or rejected (item 10b).
        EventType(
            "approval_decided", 2, "deployment-agent", frozenset({WEBHOOK, POLLER})
        ),
        EventType("pr_opened", 3, "review-agent", frozenset({WEBHOOK, POLLER})),
        EventType("pr_updated", 3, "review-agent", frozenset({WEBHOOK, POLLER})),
        EventType("poll_github", 4, "poller", frozenset({TIMER})),
        # CI and delivery metrics for Prometheus (item 11b).
        EventType("export_metrics", 5, "metrics-exporter", frozenset({TIMER})),
        # The monitoring agent's run (item 12b): alerts, approvals, security,
        # the digest. It sends notifications, so it doesn't run while frozen.
        EventType("monitor_staging", 2, "monitoring-agent", frozenset({TIMER})),
        # The monitoring server opened an incident for firing alerts (item 12a);
        # only it may publish this. The incident agent works it (item 13b).
        EventType(
            "incident_opened", 1, "incident-agent", frozenset({SERVER_MONITORING})
        ),
        # Someone other than the incident agent added a timeline entry, such
        # as the monitoring agent's "cleared" or the deployment agent's
        # rollback (item 13a, D71): the incident agent looks again (item 13b).
        EventType(
            "incident_updated", 1, "incident-agent", frozenset({SERVER_MONITORING})
        ),
        # The incident agent asked for a rollback (request_rollback on the
        # containers server, item 13a, D70); the deployment agent asks
        # Christopher to approve it (item 13b).
        EventType(
            "rollback_requested",
            1,
            "deployment-agent",
            frozenset({SERVER_CONTAINERS}),
        ),
        # Once a week the deployment agent asks to delete merged branches and
        # finished demos (item 14b, D84): maintenance, so it goes last.
        EventType("clean_branches", 5, "deployment-agent", frozenset({TIMER})),
        # Every hour (item 15b): did anyone change the platform or the GitHub
        # settings by hand (the monitoring agent tells Christopher), and is
        # there something Terraform should change (the deployment agent asks)?
        EventType("check_drift", 4, "monitoring-agent", frozenset({TIMER})),
        EventType("plan_platform", 5, "deployment-agent", frozenset({TIMER})),
    )
}
# Item 12b's monitoring agent runs on a timer and works out what changed
# itself, so there is no alert_changed (D61).

FAILED = frozenset({"failure", "timed_out", "startup_failure"})
DEFAULT_WORKFLOWS = (".github/workflows/ci.yml",)
APPROVAL_WORKFLOW = ".github/workflows/approval.yml"
_SHA = re.compile(r"^[0-9a-f]{40}$")
_COMMIT_TARGET = re.compile(r"^commit:([0-9a-f]{40})$")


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


def approval_events(
    run: Mapping[str, Any], *, source: str, default_branch: str
) -> list[NewEvent]:
    """A finished run of the approval workflow: approval_decided.

    Only runs that look like request_approval's (dispatched on the default
    branch, with its title) count. The event is a hint, not a proof: the
    deployment agent asks check_approval, and the containers server checks the
    approval with GitHub itself before it deploys.
    """
    parsed = parse_title(str(run.get("title") or ""))
    if (
        parsed is None
        or run.get("event") != "workflow_dispatch"
        or run.get("branch") != default_branch
        or run.get("conclusion") is None
        or run.get("from_fork") is not False
    ):
        return []
    request_id, subject = parsed
    facts: dict[str, Any] = {
        "run_id": int(run["id"]),
        "request_id": request_id,
        "action": subject.action,
        "target": subject.target,
        "fingerprint": subject.fingerprint,
        "conclusion": run.get("conclusion"),
    }
    commit = _COMMIT_TARGET.match(subject.target)
    if (
        subject.action in ("deploy", "rollback")  # rollbacks: item 13b
        and commit
        and commit[1] == subject.fingerprint
    ):
        facts["sha"] = commit[1]
    return [NewEvent("approval_decided", f"approval:{facts['run_id']}", source, facts)]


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
    # Runs of a workflow dispatched on a branch name it as "path@ref".
    if str(run.get("workflow_file") or "").split("@")[0] == APPROVAL_WORKFLOW:
        return approval_events(run, source=source, default_branch=default_branch)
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
                "title": run.get("display_title"),
                "from_fork": (run.get("head_repository") or {}).get("full_name")
                != repo,
            },
            source=WEBHOOK,
            workflows=workflows,
            default_branch=default_branch,
        )
    return []
