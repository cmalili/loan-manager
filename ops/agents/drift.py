"""monitoring-agent-staging watches for changes made by hand (item 15b).

  python -m ops.agents.monitoring --env-file ... --drift [--dry-run] [--json]

Every hour (event check_drift) it asks the iac server to compare the platform
and the GitHub settings with their configuration, and tells Christopher only
what he has to do something about, as a security notification:

- governance: a setting of the merge gate or the approval environment in
  GitHub differs. These rules hold the agents in, and no agent can change them
  back (D9), so this can't wait for the digest.
- governance, no difference, but the ruleset was edited: GitHub doesn't show
  this App who may bypass the ruleset, so an edit is all it can report (D91).
- platform: something a plan can't fix, such as a container attached to
  another network by hand (D92). What a plan can fix, the deployment agent
  asks about; the digest mentions it.

Each difference is pushed once, and once more when it's gone. As in the
5-minute runs, the record of what was sent is the monitoring server's
(D62): the newest `drift:<config>:` or `drift-over:<config>` key says whether
Christopher already knows. A difference that stays for a week is pushed again,
because the record the agent reads goes back a week.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Any

from ops.agents.common import printable
from ops.agents.config import AgentSettings
from ops.agents.mcp import McpSession, SessionError, ToolOutcome, correlation_id
from ops.common.keys import read_key_file

NEEDED_IAC_TOOLS = {"check_drift"}
WEEK_MIN = 7 * 24 * 60
EDIT_WINDOW_S = 7 * 24 * 3600
TITLES = {
    "governance": "GitHub's protection rules were changed",
    "platform": "The platform was changed by hand",
}


@dataclass
class Report:
    identity: str
    correlation_id: str
    dry_run: bool = False
    states: dict[str, str] = field(default_factory=dict)
    pushes: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    summary: str = ""

    @property
    def error(self) -> str | None:
        return "; ".join(self.errors) if self.errors else None


def _epoch(text: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _failed(tool: str, outcome: ToolOutcome) -> str:
    return f"{tool}: {outcome.error_code}: {outcome.data.get('message')}"


def drift_line(report: dict[str, Any]) -> str:
    """The daily digest's line: both comparisons, and who has to act."""
    parts = [report["summary"]]
    platform = report.get("platform") or {}
    earlier = platform.get("earlier") or {}
    if platform.get("status") == "drift" and earlier.get("request_id"):
        parts.append(f"(asked: {earlier['request_id']}, plan {earlier['plan']})")
    parts += [note for note in platform.get("notes", []) if "git pull" in note]
    return ("Drift: " + " ".join(parts))[:500]


async def read_drift_line(open_iac: Callable[[], McpSession]) -> str:
    """For the digest; an outage only says so."""
    try:
        async with open_iac() as iac:
            found = await iac.call("check_drift", {"config": "both"})
    except SessionError as err:
        return f"Drift: unknown ({err.message})"
    if not found.ok:
        return f"Drift: unknown ({found.data.get('message')})"
    return drift_line(found.data)


class Watch:
    def __init__(
        self,
        report: Report,
        monitoring: McpSession,
        sent: list[dict[str, Any]],
        clock: Callable[[], float],
    ) -> None:
        self.report = report
        self.mon = monitoring
        self.sent = sent
        self.clock = clock

    def last(self, config: str) -> dict[str, Any] | None:
        """The newest thing Christopher was told about this configuration."""
        about = (f"drift:{config}:", f"drift-over:{config}@", f"drift-edit:{config}@")
        mine = [n for n in self.sent if str(n["key"]).startswith(about)]
        return max(mine, key=lambda n: _epoch(n["sent_at"]) or 0, default=None)

    async def notify(self, what: str, **arguments: Any) -> None:
        self.report.pushes.append(what)
        if self.report.dry_run:
            self.report.actions.append(
                {"tool": "send_alert", "ok": True, "dry_run": True, **arguments}
            )
            return
        outcome = await self.mon.call(
            "send_alert",
            {"severity": "high", "dedupe_minutes": WEEK_MIN, **arguments},
        )
        self.report.actions.append(
            {
                "tool": "send_alert",
                "ok": outcome.ok,
                "result": {
                    "key": outcome.data.get("key"),
                    "sent": outcome.data.get("sent"),
                    "message": str(outcome.data.get("message"))[:200],
                },
            }
        )
        if not outcome.ok:
            self.report.errors.append(_failed("send_alert", outcome))

    async def look(self, drift: dict[str, Any]) -> None:
        config = drift["config"]
        if drift["status"] == "unknown":
            self.report.states[config] = "unknown"
            self.report.errors.append(drift["summary"])
            return
        items = [
            item
            for item in drift["items"]
            if config == "governance" or not item["by_plan"]
        ]
        others = len(drift["items"]) - len(items)
        self.report.states[config] = (
            f"{len(items)} to look at"
            if items
            else f"{others} for a plan"
            if others
            else "in sync"
        )
        last = self.last(config)
        open_key = (
            str(last["key"])
            if last and str(last["key"]).startswith(f"drift:{config}:")
            else None
        )
        link = {"link": drift["link"]} if drift.get("link") else {}
        stamp = _stamp(self.clock(), drift)
        if items:
            # Only the part Christopher is told about decides what is new: a
            # platform change for a plan, beside it, comes and goes.
            mark = _mark(config, drift, items)
            if open_key and open_key.startswith(f"drift:{config}:{mark}@"):
                return
            lines = [f"- {i['resource']} {i['what']}" for i in items[:6]]
            if len(items) > 6:
                lines.append(f"- and {len(items) - 6} more")
            await self.notify(
                f"{config} changed",
                kind="security",
                title=TITLES[config],
                message="\n".join(
                    [
                        *lines,
                        "",
                        *([_edited(drift)] if drift.get("edited_at") else []),
                        "If this wasn't you, change it back now and look at who has "
                        "access to your GitHub account."
                        if config == "governance"
                        else items[0]["fix"],
                    ]
                )[:1500],
                key=f"drift:{config}:{mark}@{stamp}",
                reason=f"{config} differs from its configuration",
                **link,
            )
        elif open_key:
            await self.notify(
                f"{config} back",
                kind="resolved",
                title=f"{TITLES[config]}, and match the configuration again"
                if config == "governance"
                else "What was changed by hand on the platform is undone",
                message="\n".join(
                    [
                        f"{config.capitalize()} matches its configuration.",
                        *([_edited(drift)] if drift.get("edited_at") else []),
                    ]
                ),
                key=f"drift-over:{config}@{stamp}",
                reason=f"{config} matches its configuration again",
                **link,
            )
        else:
            await self.edited(drift, last, link)

    async def edited(
        self, drift: dict[str, Any], last: dict[str, Any] | None, link: dict[str, str]
    ) -> None:
        """An edit Christopher hasn't been told about, with nothing to show for
        it. Every push names the newest edit, and its key keeps that date."""
        at = _epoch(drift.get("edited_at"))
        if at is None or self.clock() - at > EDIT_WINDOW_S:
            return
        if last is not None and _told(str(last["key"])) >= int(at):
            return
        config = drift["config"]
        await self.notify(
            f"{config} edited",
            kind="security",
            title="GitHub's merge gate was edited",
            message="Every setting this server can see still matches the configuration.\n"
            + _edited(drift),
            key=f"drift-edit:{config}@{_stamp(at, drift)}",
            reason="the ruleset was edited",
            **link,
        )


def _mark(config: str, drift: dict[str, Any], items: list[dict[str, Any]]) -> str:
    if config == "governance":
        return str(drift["fingerprint"])
    text = "\n".join(sorted(f"{i['resource']} {i['what']}" for i in items))
    return sha256(text.encode()).hexdigest()[:16]


def _stamp(at: float, drift: dict[str, Any]) -> str:
    """When, and after a dot the newest ruleset edit that the message names."""
    edit = _epoch(drift.get("edited_at"))
    return str(int(at)) + (f".{int(edit)}" if edit is not None else "")


def _told(key: str) -> int:
    """The edit an earlier message named, from its key. Not the time it was
    sent: an edit made while that check ran would be missed."""
    _, _, edit = key.rpartition("@")[2].partition(".")
    return int(edit) if edit.isdigit() else 0


def _edited(drift: dict[str, Any]) -> str:
    return (
        f"The ruleset was last edited {drift['edited_at']}. Who may bypass it isn't "
        "visible to the agents: look at its bypass list."
    )


async def handle_drift(
    settings: AgentSettings,
    *,
    dry_run: bool = False,
    transport: Any = None,
    cid: str | None = None,
    clock: Callable[[], float] = time.time,
) -> Report:
    key = read_key_file(settings.key_file)
    cid = cid or correlation_id(settings.identity, "drift")
    report = Report(identity=settings.identity, correlation_id=cid, dry_run=dry_run)
    common = {
        "identity": settings.identity,
        "correlation_id": cid,
        "transport": transport,
    }
    async with McpSession(
        settings.iac_url, key, read_timeout_s=settings.iac_timeout_s, **common
    ) as iac:
        found = await iac.call("check_drift", {"config": "both"})
    if not found.ok:
        report.errors.append(_failed("check_drift", found))
    else:
        async with McpSession(
            settings.monitoring_url,
            key,
            read_timeout_s=settings.monitoring_timeout_s,
            **common,
        ) as monitoring:
            sent = await monitoring.call(
                "get_notifications", {"since_hours": 168, "limit": 200}
            )
            if not sent.ok:
                # Without the record it can't tell new from old: send nothing.
                report.errors.append(_failed("get_notifications", sent))
            else:
                watch = Watch(report, monitoring, sent.data["notifications"], clock)
                for config in ("governance", "platform"):
                    await watch.look(found.data[config])
    report.summary = summarize(report)
    return report


def summarize(report: Report) -> str:
    """One line for the event log; quiet runs start with "nothing new"."""
    states = ", ".join(f"{config} {state}" for config, state in report.states.items())
    if report.errors:
        text = f"error: {report.error}"
    elif report.pushes:
        verb = "would push" if report.dry_run else "pushed"
        text = f"{verb}: {', '.join(report.pushes)} ({states})"
    else:
        text = f"nothing new ({states})"
    return text[:300]


def render(report: Report) -> str:
    out = [f"{report.identity} · correlation ID {report.correlation_id}"]
    out += [
        f"{config.capitalize()}: {state}" for config, state in report.states.items()
    ]
    for action in report.actions:
        if action.get("dry_run"):
            out.append(f"Would push: {action['title']}\n{action['message']}")
        else:
            out.append(
                f"{'Done' if action['ok'] else 'Failed'}: {action['result']['message']}"
            )
    out += [f"Error: {error}" for error in report.errors]
    out.append(f"Summary: {report.summary}")
    return "\n".join(printable(line) for line in "\n".join(out).split("\n"))
