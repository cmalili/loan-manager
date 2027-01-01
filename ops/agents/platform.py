"""deployment-agent-staging keeps the platform as it's configured (item 15b).

  python -m ops.agents.deployment --env-file ... --platform
  python -m ops.agents.deployment --env-file ... --platform --request-id apr-...

Every hour (event plan_platform) it asks the iac server whether the platform
matches its configuration. If something a plan can fix differs, because
someone changed it by hand or because master has a newer configuration, it
saves a plan and asks Christopher to approve it. When he approves
(approval_decided), it applies exactly that plan and follows it to the end.

It asks once (D95). Before it plans, it looks at what became of the last plan
for the very same change:

- waiting for Christopher: nothing to do;
- he said no: that stands until the change itself is a different one;
- approved, but the event never arrived: apply it now;
- applied, and the change is there again or still: a change that came back is
  asked about again, one that the apply couldn't make needs a person;
- failed: a person should look; it asks again after a day;
- expired: ask again.

There is no model here: every apply waits for Christopher, whatever a model
would think of it, and the approval page shows him the plan itself (D96). The
iac server enforces all of it again.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ops.agents.common import printable
from ops.agents.config import AgentSettings
from ops.agents.mcp import McpSession, ToolOutcome, correlation_id
from ops.common.keys import read_key_file

NEEDED_IAC_TOOLS = {"check_drift", "plan_changes", "apply_changes", "get_plan_status"}
TARGET = re.compile(r"^platform:([1-9]\d{0,8})$")
REASON_CHARS = 300  # request_approval's limit
FAILED_REST_H = 24  # a change whose apply failed isn't asked about again sooner


@dataclass
class Report:
    identity: str
    correlation_id: str
    dry_run: bool = False
    request_id: str | None = None
    # none, blocked (a person must act first), wait, ask, apply
    decision: str = ""
    why: str = ""
    plan: int | None = None
    changes: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None  # the apply's end
    notes: list[str] = field(default_factory=list)
    retry: bool = False  # blocked for now: the dispatcher should try again
    error: str | None = None
    summary: str = ""


def _failed(tool: str, outcome: ToolOutcome) -> str:
    return f"{tool}: {outcome.error_code}: {outcome.data.get('message')}"


def reason_for(items: list[dict[str, Any]]) -> str:
    """Why this plan exists, in a line for the approval page."""
    by_hand = [i for i in items if i["cause"] == "by hand"]
    newer = [i for i in items if i["cause"] != "by hand"]
    parts = []
    if by_hand:
        parts.append(
            "Undo what was changed by hand: "
            + "; ".join(f"{i['resource']} {i['what']}" for i in by_hand)
        )
    if newer:
        parts.append(
            "Apply the configuration on master: "
            + ", ".join(i["resource"] for i in newer)
        )
    text = ". ".join(parts)
    return text if len(text) <= REASON_CHARS else text[: REASON_CHARS - 1] + "…"


class Work:
    def __init__(
        self,
        report: Report,
        settings: AgentSettings,
        cicd: McpSession,
        iac: McpSession,
        *,
        sleep: Callable[[float], Awaitable[None]],
        poll_s: float,
    ) -> None:
        self.report = report
        self.settings = settings
        self.cicd = cicd
        self.iac = iac
        self._sleep = sleep
        self._poll_s = poll_s

    def done(self, decision: str, why: str) -> None:
        self.report.decision, self.report.why = decision, why

    async def write(
        self, session: McpSession, tool: str, arguments: dict[str, Any]
    ) -> ToolOutcome:
        outcome = await session.call(tool, arguments)
        self.report.actions.append(
            {"tool": tool, "ok": outcome.ok, "result": outcome.data}
        )
        return outcome

    # ---- looking for something to do ------------------------------------------------

    async def look(self) -> None:
        found = await self.iac.call("check_drift", {"config": "platform"})
        if not found.ok:
            self.report.error = _failed("check_drift", found)
            return
        drift = found.data["platform"]
        self.report.notes += drift["notes"] if drift["status"] != "unknown" else []
        if drift["status"] == "unknown":
            self.report.error = drift["summary"]
            return
        items = [item for item in drift["items"] if item["by_plan"]]
        self.report.changes = [f"{i['resource']} {i['what']}" for i in items]
        if not items:
            behind = next((n for n in drift["notes"] if "git pull" in n), None)
            if behind:
                self.done("blocked", behind)
            else:
                self.done("none", "the platform matches its configuration")
            return
        earlier = drift.get("earlier")
        if earlier and await self.settled(earlier):
            return
        await self.ask(items)

    async def settled(self, earlier: dict[str, Any]) -> bool:
        """What became of the last plan for this very change. True when that
        decides this run; False to plan it and ask."""
        number, request_id = earlier["plan"], earlier.get("request_id")
        self.report.plan = number
        if earlier["status"] == "applying":
            self.done("none", f"plan {number} is being applied")
            return True
        if earlier["status"] == "failed":
            if earlier["hours"] >= FAILED_REST_H:
                return False
            self.done(
                "blocked",
                f"plan {number} for this change failed, so a person should look "
                "(get_plan_status says why); the agent asks again after a day",
            )
            return True
        if earlier["status"] == "applied":
            if earlier.get("worked"):
                return False  # it worked, and someone changed it again
            self.done(
                "blocked",
                f"plan {number} was applied and the change is still there: Terraform "
                "can't make it, so it needs a person",
            )
            return True
        if not request_id:
            return False
        checked = await self.cicd.call("check_approval", {"request_id": request_id})
        if not checked.ok:
            self.report.error = _failed("check_approval", checked)
            return True
        status = checked.data["status"]
        if status == "pending":
            self.done(
                "none", f"{request_id} (plan {number}) already waits for Christopher"
            )
        elif status == "rejected":
            self.done("none", f"Christopher said no to this change ({request_id})")
        elif status == "approved":
            if earlier.get("requested_by") != self.report.identity:
                self.done("none", f"{request_id} is {earlier.get('requested_by')}'s")
            else:  # approved, but its event never came
                self.report.request_id = request_id
                await self.apply(number)
        else:  # expired or invalid
            return False
        return True

    async def ask(self, items: list[dict[str, Any]]) -> None:
        reason = reason_for(items)
        if self.report.dry_run:
            self.done("ask", reason)
            return
        made = await self.iac.call("plan_changes", {})
        if not made.ok:
            self.report.error = _failed("plan_changes", made)
            return
        plan = made.data
        self.report.plan = plan["plan"]
        if plan["plan"] is None:  # put back in the meantime
            self.done("none", "the platform matches its configuration")
            return
        if plan["blockers"]:
            self.done("blocked", "; ".join(plan["blockers"]))
            return
        asked = await self.write(
            self.cicd,
            "request_approval",
            {"action": "apply", "target": plan["target"], "reason": reason},
        )
        if not asked.ok:
            self.report.error = _failed("request_approval", asked)
            return
        self.report.request_id = asked.data["request_id"]
        self.done("ask", f"plan {plan['plan']}. {reason}")

    # ---- an approval Christopher decided ----------------------------------------------

    async def decided(self, request_id: str) -> None:
        checked = await self.cicd.call("check_approval", {"request_id": request_id})
        if not checked.ok:
            self.report.error = _failed("check_approval", checked)
            return
        approval = checked.data
        match = TARGET.match(str(approval.get("target")))
        if approval.get("action") != "apply" or match is None:
            self.done("none", f"{request_id} isn't for a platform plan")
        elif approval.get("requested_by") != self.report.identity:
            # Christopher's own requests from the console stay his (D45).
            self.done(
                "none", f"{request_id} was asked for by {approval['requested_by']}"
            )
        elif approval.get("status") != "approved":
            self.report.plan = int(match[1])
            self.done("none", f"{request_id} is {approval.get('status')}")
        else:
            await self.apply(int(match[1]))

    async def apply(self, number: int) -> None:
        self.report.plan = number
        self.done("apply", f"Christopher approved plan {number}")
        if self.report.dry_run:
            return
        started = await self.write(
            self.iac,
            "apply_changes",
            {"plan": number, "reason": f"Approved: {self.report.request_id}"},
        )
        if not started.ok:
            message = str(started.data.get("message"))
            if started.data.get("retry_safe"):  # a deployment or a plan is running
                self.done("wait", message)
                self.report.retry = True
            elif started.error_code in ("CONFLICT", "APPROVAL_REQUIRED", "NOT_FOUND"):
                # The plan no longer fits (a pull, a change by hand, its age):
                # the next hourly check plans afresh.
                self.done("none", f"plan {number} can't be applied any more: {message}")
            else:
                self.report.error = _failed("apply_changes", started)
            return
        await self.follow(number)

    async def follow(self, number: int) -> None:
        """Until the apply ends. It may restart the ops store, so for a while
        the server may have no answer: that isn't a failure."""
        waited = 0.0
        status: dict[str, Any] = {"status": "applying", "summary": ""}
        while True:
            found = await self.iac.call("get_plan_status", {"plan": number})
            if found.ok:
                status = found.data
            if status["status"] != "applying" or waited >= self.settings.deploy_wait_s:
                break
            await self._sleep(self._poll_s)
            waited += self._poll_s
        self.report.result = {
            "status": status["status"],
            "summary": status["summary"],
            "steps": [
                {"name": s["name"], "status": s["status"], "detail": s["detail"][:300]}
                for s in status.get("steps", [])
            ],
        }
        if status["status"] == "applying":
            self.report.notes.append("Still running: get_plan_status shows its end.")
        elif status["status"] == "failed":
            # The PlatformApplyFailed alert tells Christopher; this is the record.
            await self.write(
                self.cicd,
                "log_audit_event",
                {
                    "kind": "handoff",
                    "summary": f"Platform plan {number} failed and needs a person",
                    "ref": f"platform:{number}",
                },
            )


def summarize(report: Report) -> str:
    """One line for the event log (the dispatcher shows it)."""
    if report.error:
        return f"error: {report.error}"[:300]
    if report.result:
        status = report.result["status"]
        if status == "applied":
            detail = "; ".join(
                s["detail"] for s in report.result["steps"] if s["name"] != "backup"
            )
            return f"applied plan {report.plan}: {detail}"[:300]
        if status == "failed":
            return report.result["summary"][:300]
        return f"plan {report.plan} is still being applied"
    if report.decision == "ask":
        verb = "would ask" if report.dry_run else f"asked for {report.request_id}"
        return f"{verb}: {report.why}"[:300]
    if report.decision == "apply":
        return f"would apply plan {report.plan}"
    label = {"none": "nothing to do", "wait": "waiting"}.get(
        report.decision, report.decision
    )
    return f"{label}: {report.why}"[:300]


def render(report: Report) -> str:
    out = [f"{report.identity} · correlation ID {report.correlation_id}"]
    out += [f"Differs: {change}" for change in report.changes]
    out += [f"Note: {note}" for note in report.notes]
    for action in report.actions:
        data = action["result"] or {}
        out.append(
            f"{'Done' if action['ok'] else 'Refused'}: {action['tool']}: "
            f"{data.get('message') or data.get('code') or ''}"
        )
        if data.get("url"):
            out.append(f"  {data['url']}")
    if report.result:
        out += [
            f"  {s['name']}: {s['status']}: {s['detail']}"
            for s in report.result["steps"]
        ]
    out.append(f"Summary: {report.summary}")
    return "\n".join(printable(line) for line in out)


async def handle_platform(
    settings: AgentSettings,
    *,
    request_id: str | None = None,
    dry_run: bool = False,
    transport: Any = None,
    cid: str | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    poll_s: float = 5.0,
) -> Report:
    """--platform: look for a change to ask about; with --request-id: act on
    Christopher's decision."""
    key = read_key_file(settings.key_file)
    cid = cid or correlation_id(settings.identity, "platform")
    report = Report(
        identity=settings.identity,
        correlation_id=cid,
        dry_run=dry_run,
        request_id=request_id,
    )
    common = {
        "identity": settings.identity,
        "correlation_id": cid,
        "transport": transport,
    }
    async with (
        McpSession(
            settings.cicd_url, key, read_timeout_s=settings.cicd_timeout_s, **common
        ) as cicd,
        McpSession(
            settings.iac_url, key, read_timeout_s=settings.iac_timeout_s, **common
        ) as iac,
    ):
        work = Work(report, settings, cicd, iac, sleep=sleep, poll_s=poll_s)
        if request_id:
            await work.decided(request_id)
        else:
            await work.look()
    report.summary = summarize(report)
    return report
