"""Incidents as issues in the private repository `loan-manager-incidents` (design D57).

Shared by the monitoring server, which opens and updates them, and the
containers server, which reads them before an incident-only action (item 13a,
D66): both apply the same rule for what counts.

An issue counts as an incident only if the monitoring server's own App opened
it (its bot is the author) and its body starts with the incident marker, which
names the alerts it covers:

    <!-- lm-ops incident v1 alerts:StagingBackendDown,StagingNotReady severity:critical by:monitoring-agent-staging -->

An issue Christopher opens by hand, or one anybody else writes, is not an
incident, so it can't unlock the incident powers of item 13. The timeline is
the comments: the App's entries carry their own marker and the identity that
asked for them; comments by the approvers in ops/policy.yaml are shown as
people's entries; everyone else's comments are ignored.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ops.common.errors import ErrorCode, OpsError
from ops.common.github import GitHubClient

INCIDENT_LABEL = "incident"
SEVERITY_LABELS = {
    "critical": ("severity:critical", "b60205"),
    "high": ("severity:high", "d93f0b"),
}
MARKER = re.compile(
    r"<!-- lm-ops incident v1 alerts:([A-Za-z0-9_:,]{1,600}) "
    r"severity:([a-z]+) by:([a-z0-9-]{1,64}) -->"
)
ENTRY = re.compile(r"<!-- lm-ops entry v1 kind:([a-z]{1,20}) by:([a-z0-9-]{1,64}) -->")
ALERT_NAME = re.compile(r"^[A-Za-z_:][A-Za-z0-9_:]{0,99}$")
MAX_ENTRIES = 50
MAX_ENTRY_CHARS = 1500


def marker(alerts: Sequence[str], severity: str, opened_by: str) -> str:
    return (
        f"<!-- lm-ops incident v1 alerts:{','.join(alerts)} "
        f"severity:{severity} by:{opened_by} -->"
    )


def entry_marker(kind: str, by: str) -> str:
    return f"<!-- lm-ops entry v1 kind:{kind} by:{by} -->"


@dataclass(frozen=True)
class Incident:
    number: int
    url: str
    title: str
    open: bool
    severity: str
    alerts: tuple[str, ...]
    opened_by: str
    created_at: str
    closed_at: str | None
    body: str


def parse_incident(issue: dict[str, Any], bot_login: str) -> Incident | None:
    """The incident an issue records, or None if it isn't one the App opened."""
    if "pull_request" in issue:
        return None
    if (issue.get("user") or {}).get("login") != bot_login:
        return None
    body = str(issue.get("body") or "")
    found = MARKER.search(body)
    if found is None:
        return None
    alerts = tuple(a for a in found.group(1).split(",") if ALERT_NAME.match(a))
    if not alerts:
        return None
    return Incident(
        number=int(issue["number"]),
        url=str(issue.get("html_url") or ""),
        title=str(issue.get("title") or ""),
        open=issue.get("state") == "open",
        severity=found.group(2),
        alerts=alerts,
        opened_by=found.group(3),
        created_at=str(issue.get("created_at") or ""),
        closed_at=issue.get("closed_at"),
        body=body,
    )


def timeline(
    comments: Sequence[dict[str, Any]], *, bot_login: str, approvers: Sequence[str]
) -> list[dict[str, str]]:
    """Entries from the App (with the identity that asked) and from approvers; nobody else."""
    entries = []
    for comment in comments:
        login = str((comment.get("user") or {}).get("login") or "")
        body = str(comment.get("body") or "")
        if login == bot_login:
            found = ENTRY.search(body)
            if found is None:
                continue
            kind, by = found.group(1), found.group(2)
            text = ENTRY.sub("", body)
        elif login in approvers:
            kind, by, text = "human", login, body
        else:
            continue
        entries.append(
            {
                "at": str(comment.get("created_at") or ""),
                "by": by,
                "kind": kind,
                "text": text.strip()[:MAX_ENTRY_CHARS],
            }
        )
    return entries[-MAX_ENTRIES:]


class IncidentRepo:
    """The incidents repository, through the monitoring App's installation tokens."""

    def __init__(self, github: GitHubClient, *, bot_login: str) -> None:
        self.github = github
        self.repo = github.repo
        self.bot_login = bot_login
        self._labels_ready: set[str] = set()

    async def ensure_labels(self, severity: str) -> None:
        wanted = [(INCIDENT_LABEL, "5319e7", "Opened by the lm-ops monitoring server")]
        if severity in SEVERITY_LABELS:
            name, color = SEVERITY_LABELS[severity]
            wanted.append((name, color, f"Incident severity: {severity}"))
        for name, color, description in wanted:
            if name in self._labels_ready:
                continue
            try:
                await self.github.get_json(f"/repos/{self.repo}/labels/{name}")
            except OpsError as err:
                if err.code is not ErrorCode.NOT_FOUND:
                    raise
                try:
                    await self.github.send(
                        "POST",
                        f"/repos/{self.repo}/labels",
                        {"name": name, "color": color, "description": description},
                    )
                except OpsError as create_err:
                    # 422: another call created it in the meantime.
                    if create_err.code is not ErrorCode.INVALID_INPUT:
                        raise
            self._labels_ready.add(name)

    async def _issues(self, params: dict[str, Any]) -> list[Incident]:
        found = []
        for page in range(1, 4):
            issues = await self.github.get_json(
                f"/repos/{self.repo}/issues",
                {"labels": INCIDENT_LABEL, "per_page": 100, "page": page, **params},
            )
            for issue in issues or []:
                incident = parse_incident(issue, self.bot_login)
                if incident is not None:
                    found.append(incident)
            if len(issues or []) < 100:
                break
        return found

    async def open_incidents(self) -> list[Incident]:
        return await self._issues(
            {"state": "open", "sort": "created", "direction": "asc"}
        )

    async def recent(self, *, since_iso: str) -> list[Incident]:
        """Open and closed incidents updated since then, newest first."""
        return await self._issues(
            {"state": "all", "since": since_iso, "sort": "created", "direction": "desc"}
        )

    async def get(self, number: int) -> Incident:
        try:
            issue = await self.github.get_json(f"/repos/{self.repo}/issues/{number}")
        except OpsError as err:
            if err.code is ErrorCode.NOT_FOUND:
                raise not_an_incident(number) from err
            raise
        incident = parse_incident(issue, self.bot_login)
        if incident is None:
            raise not_an_incident(number)
        return incident

    async def comments(self, number: int) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in range(1, 4):
            batch = await self.github.get_json(
                f"/repos/{self.repo}/issues/{number}/comments",
                {"per_page": 100, "page": page},
            )
            found.extend(batch or [])
            if len(batch or []) < 100:
                break
        return found

    async def create(self, *, title: str, body: str, severity: str) -> Incident:
        await self.ensure_labels(severity)
        labels = [INCIDENT_LABEL]
        if severity in SEVERITY_LABELS:
            labels.append(SEVERITY_LABELS[severity][0])
        issue = await self.github.send(
            "POST",
            f"/repos/{self.repo}/issues",
            {"title": title, "body": body, "labels": labels},
        )
        incident = parse_incident(issue, self.bot_login)
        if incident is None:
            raise OpsError(
                ErrorCode.UPSTREAM_PERMISSION_DENIED,
                f"Issue #{issue.get('number')} wasn't written by {self.bot_login}: is the "
                "server using its App (not a token file)?",
                remediation="Run the monitoring server with LM_OPS_MONITORING_APP_ID and "
                "LM_OPS_MONITORING_APP_KEY_FILE.",
            )
        return incident

    async def rewrite_marker(
        self, incident: Incident, alerts: Sequence[str]
    ) -> Incident:
        """Record more alerts on an open incident (its body's marker line)."""
        body = MARKER.sub(
            marker(alerts, incident.severity, incident.opened_by),
            incident.body,
            count=1,
        )
        issue = await self.github.send(
            "PATCH", f"/repos/{self.repo}/issues/{incident.number}", {"body": body}
        )
        updated = parse_incident(issue, self.bot_login)
        return updated or incident

    async def comment(self, number: int, body: str) -> dict[str, Any]:
        return await self.github.send(
            "POST", f"/repos/{self.repo}/issues/{number}/comments", {"body": body}
        )

    async def close(self, number: int) -> Incident:
        issue = await self.github.send(
            "PATCH",
            f"/repos/{self.repo}/issues/{number}",
            {"state": "closed", "state_reason": "completed"},
        )
        incident = parse_incident(issue, self.bot_login)
        if incident is None:
            raise not_an_incident(number)
        return incident


def not_an_incident(number: int) -> OpsError:
    return OpsError(
        ErrorCode.NOT_FOUND,
        f"#{number} isn't an incident: only issues the monitoring server opened count.",
        remediation="get_incidents lists the incidents and their numbers.",
    )
