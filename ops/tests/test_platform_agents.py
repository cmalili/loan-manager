"""Item 15b: the agents use the iac server on their own.

The monitoring agent's hourly drift watch and the deployment agent's platform
runs, against the real iac, cicd and monitoring servers on one ops store. The
stand-in Terraform and the fake GitHub come from test_iac_server.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from ops.agents import drift, platform
from ops.agents.config import AgentSettings
from ops.agents.drift import handle_drift
from ops.agents.monitoring import _short_target
from ops.agents.platform import handle_platform, reason_for
from ops.common import deployments, plans
from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.events import queue
from ops.events.dispatcher import HANDLERS, TIMER_PAYLOADS
from ops.events.model import TIMER, TYPES, NewEvent
from ops.servers.cicd.approvals import ApprovalService
from ops.servers.cicd.server import build_server as build_cicd
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import (
    POLICY_FILE,
    REPO,
    Clock,
    make_scenario_service,
    running_app,
    write_identities,
)
from ops.tests.test_agents import TERRA
from ops.tests.test_iac_server import (
    IN_SYNC,
    changed,
    container,
    governance_plan,
    iac_stack,
    restart_changed_by_hand,
)
from ops.tests.test_monitoring_agent import Router
from ops.tests.test_monitoring_server import monitoring_stack

CICD, MONITORING, IAC = 18101, 18103, 18105
DA, MA, OP = (
    "deployment-agent-staging",
    "monitoring-agent-staging",
    "operator-console",
)


async def no_sleep(_: float) -> None:
    await asyncio.sleep(0.02)


def rules_changed(value: str) -> dict[str, Any]:
    """A newer alert rule on master: a label changes, so Prometheus is replaced."""
    return {
        "resource_changes": [
            changed(
                "docker_container.prometheus",
                ["delete", "create"],
                container("prometheus", labels=[{"label": "hash", "value": "0"}]),
                container("prometheus", labels=[{"label": "hash", "value": value}]),
                after_unknown={"network_data": True},
                replace_paths=[["labels"]],
            )
        ]
    }


@needs_store
class PlatformAgentCase(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = self.tmp = Path(self._tmp.name)
        self.keys = write_identities(tmp, [DA, MA, OP])
        self.policy = Policy.from_file(POLICY_FILE)
        verifier = KeyVerifier(load_identities(tmp / "identities.json"))
        stack = iac_stack(tmp, self.store, self.store_settings, policy=self.policy)
        self.bench, self.github, self.client = stack.bench, stack.github, stack.client
        self.iac_service, self.iac = stack.service, stack.server
        self.audit = AuditLog(tmp / "audit", "cicd")
        cicd_service = make_scenario_service(self.github, Clock())
        self.cicd_github = cicd_service.github
        self.approvals = ApprovalService(
            cicd_service, self.store, lambda: self.policy, "lm-ops-cicd"
        )
        self.cicd = build_cicd(
            cicd_service,
            verifier=verifier,
            audit=self.audit,
            policy=lambda: self.policy,
            guard=WriteGuard(self.store, "cicd", lambda: self.policy),
            approvals=self.approvals,
        )
        self.monitoring = monitoring_stack(
            tmp, self.store, self.store_settings, policy=self.policy, clock=time.time
        )
        self.ntfy = self.monitoring.ntfy

    async def asyncTearDown(self) -> None:
        await self.iac_service.wait_idle()
        self.audit.close()
        await self.client.aclose()
        await self.cicd_github.aclose()
        await super().asyncTearDown()

    def settings_of(self, who: str) -> AgentSettings:
        key_file = self.tmp / f"{who}.key"
        key_file.write_text(self.keys[who] + "\n")
        key_file.chmod(0o600)
        return AgentSettings(
            identity=who,
            key_file=key_file,
            cicd_url=f"http://127.0.0.1:{CICD}/mcp",
            monitoring_url=f"http://127.0.0.1:{MONITORING}/mcp",
            iac_url=f"http://127.0.0.1:{IAC}/mcp",
            model="gpt-6.1-terra",
            reasoning_effort="low",
            openai_key_file=None,
            openai_url="https://api.openai.com/v1",
            prices=TERRA,
            weekly_cap_usd=Decimal("3"),
            run_cap_usd=Decimal("0.50"),
            ledger_file=self.tmp / "spend.jsonl",
            max_steps=3,
            max_output_tokens=2000,
            deploy_wait_s=3000,
        )

    async def served(self, work: Any, down: set[int] | None = None) -> Any:
        async with (
            running_app(self.cicd) as cicd,
            running_app(self.monitoring.server) as monitoring,
            running_app(self.iac) as iac,
        ):
            apps = {CICD: cicd, MONITORING: monitoring, IAC: iac}
            return await work(Router(apps, down))

    def platform_is(self, plan: dict[str, Any], **scenario: Any) -> None:
        self.bench.scenario(
            "platform", **{"plan": plan, "then": {"plan": IN_SYNC}, **scenario}
        )


@needs_store
class DeploymentAgentPlatformTests(PlatformAgentCase):
    async def agent(self, **options: Any) -> platform.Report:
        return await self.served(
            lambda router: handle_platform(
                self.settings_of(DA),
                transport=router,
                sleep=no_sleep,
                poll_s=0.1,
                **options,
            )
        )

    async def decided(self, state: str = "approved") -> platform.Report:
        """Christopher decides the newest request, and its event arrives."""
        run_id = max(self.github.runs)
        self.github.decide(run_id, state)
        return await self.agent(
            request_id=self.github.runs[run_id]["inputs"]["request_id"]
        )

    async def test_in_sync_there_is_nothing_to_do(self) -> None:
        report = await self.agent()
        self.assertIsNone(report.error)
        self.assertEqual(
            report.summary, "nothing to do: the platform matches its configuration"
        )
        self.assertEqual(self.github.runs, {})
        self.assertIsNone(await plans.latest(self.store))  # no plan was saved

    async def test_a_change_by_hand_is_undone_once_christopher_approves(self) -> None:
        self.platform_is(restart_changed_by_hand())
        asked = await self.agent()
        self.assertIsNone(asked.error, asked)
        self.assertEqual(asked.decision, "ask")
        self.assertRegex(asked.summary, r"^asked for apr-[0-9a-f]{12}: plan 1\. Undo")
        [run] = self.github.runs.values()
        self.assertIn(
            "Undo what was changed by hand: docker_container.grafana has restart no, "
            "and should have unless-stopped",
            run["inputs"]["summary"],
        )
        self.assertEqual(self.bench.calls("apply"), [])

        done = await self.decided()
        self.assertIsNone(done.error, done)
        self.assertEqual(
            done.summary,
            "applied plan 1: Resources: 0 added, 1 changed, 0 destroyed; "
            "a new plan has nothing left to change",
        )
        self.assertEqual(len(self.bench.calls("apply")), 1)
        self.assertEqual((await self.agent()).decision, "none")

    async def test_a_newer_configuration_says_so(self) -> None:
        self.platform_is(rules_changed("1"))
        asked = await self.agent()
        self.assertIn(
            "Apply the configuration on master: docker_container.prometheus",
            asked.summary,
        )

    async def test_it_asks_once_while_christopher_hasnt_decided(self) -> None:
        self.platform_is(restart_changed_by_hand())
        first = await self.agent()
        second = await self.agent()
        self.assertEqual(len(self.github.runs), 1)
        self.assertEqual(self.github.cancelled, [])
        self.assertEqual(
            second.summary,
            f"nothing to do: {first.request_id} (plan 1) already waits for Christopher",
        )
        self.assertEqual((await plans.latest(self.store)).id, 1)  # nor a new plan

    async def test_a_no_stands_until_the_change_is_another_one(self) -> None:
        self.platform_is(rules_changed("1"))
        await self.agent()
        refused = await self.decided("rejected")
        self.assertRegex(refused.summary, r"^nothing to do: apr-[0-9a-f]+ is rejected")
        again = await self.agent()
        self.assertIn("Christopher said no to this change", again.summary)
        self.assertEqual(len(self.github.runs), 1)
        # Another value behind the same hidden attribute is another change.
        self.platform_is(rules_changed("2"))
        other = await self.agent()
        self.assertEqual(other.decision, "ask", other)
        self.assertEqual(len(self.github.runs), 2)

    async def test_an_approval_whose_event_got_lost_is_used(self) -> None:
        self.platform_is(restart_changed_by_hand())
        await self.agent()
        self.github.decide(max(self.github.runs))
        report = await self.agent()  # the next hourly run, no request ID
        self.assertEqual(report.result["status"], "applied", report)

    async def test_an_expired_request_is_asked_again(self) -> None:
        self.platform_is(restart_changed_by_hand())
        await self.agent()
        self.github.runs[900]["created_at"] = "2026-12-01T00:00:00Z"
        report = await self.agent()
        self.assertEqual((report.decision, report.plan), ("ask", 2), report)

    async def test_a_change_that_comes_back_is_asked_about_again(self) -> None:
        self.platform_is(restart_changed_by_hand())
        await self.agent()
        await self.decided()
        self.platform_is(restart_changed_by_hand())
        report = await self.agent()
        self.assertEqual((report.decision, report.plan), ("ask", 2), report)

    async def test_a_change_terraform_cannot_make_goes_to_a_person(self) -> None:
        plan = restart_changed_by_hand()
        self.platform_is(plan, then={"plan": plan})  # applied, and still there
        await self.agent()
        done = await self.decided()
        self.assertIn("a new plan still has 0 to add, 1 to change", done.summary)
        report = await self.agent()
        self.assertTrue(report.summary.startswith("blocked: plan 1 was applied"))
        self.assertIsNone(report.error)
        self.assertEqual(len(self.github.runs), 1)

    async def test_a_failed_apply_is_handed_over_and_rests_for_a_day(self) -> None:
        self.platform_is(
            restart_changed_by_hand(), apply_err="Error: no space left on device"
        )
        await self.agent()
        failed = await self.decided()
        self.assertIn("Plan 1 failed: Error: no space left on device", failed.summary)
        self.assertEqual(
            [(a["tool"], a["ok"]) for a in failed.actions],
            [("apply_changes", True), ("log_audit_event", True)],
        )
        self.assertIn("a person should look", (await self.agent()).summary)
        async with self.store.transaction() as cur:
            await cur.execute(
                "UPDATE platform_plans SET created_at = now() - interval '25 hours'"
            )
        self.assertEqual((await self.agent()).decision, "ask")

    async def test_a_running_deployment_makes_it_wait(self) -> None:
        self.platform_is(restart_changed_by_hand())
        await self.agent()
        running = await deployments.start(
            self.store,
            kind="deploy",
            sha="a" * 40,
            previous_sha=None,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )
        waiting = await self.decided()
        self.assertTrue(waiting.retry, waiting)
        self.assertIn(f"deploy #{running} is running", waiting.summary)
        await deployments.finish(self.store, running, "succeeded", None)
        # The dispatcher tries the same event again; the approval is still good.
        self.assertEqual((await self.decided()).result["status"], "applied")

    async def test_the_consoles_requests_stay_christophers(self) -> None:
        self.platform_is(restart_changed_by_hand())
        await self.iac_service.plan(requested_by=OP, correlation_id=None)
        await self.approvals.request(
            action="apply",
            target="platform:1",
            reason="from the console",
            requested_by=OP,
            correlation_id=None,
        )
        decided = await self.decided()
        self.assertIn(f"was asked for by {OP}", decided.summary)
        found = await self.agent()
        self.assertIn(f"is {OP}'s", found.summary)
        self.assertEqual(self.bench.calls("apply"), [])

    async def test_a_checkout_behind_master_waits_for_a_pull(self) -> None:
        self.github.ahead = {
            "status": "ahead",
            "files": [{"filename": "infra/monitoring/prometheus/rules/x.yml"}],
        }
        report = await self.agent()
        self.assertTrue(report.summary.startswith("blocked: master has newer"), report)
        self.platform_is(restart_changed_by_hand())
        report = await self.agent()
        self.assertIn("git pull first", report.summary)
        self.assertEqual(self.github.runs, {})

    async def test_only_what_a_plan_can_fix_is_planned(self) -> None:
        real = container(
            "grafana",
            network_data=[
                {"network_name": "lmops-monitoring"},
                {"network_name": "lmops-staging"},
            ],
        )
        self.platform_is(
            {
                "resource_changes": [
                    changed("docker_container.grafana", ["no-op"], real, real)
                ]
            }
        )
        self.assertEqual((await self.agent()).decision, "none")

    async def test_a_comparison_that_fails_is_an_error(self) -> None:
        self.platform_is({}, plan_err="Error: no Docker here")
        report = await self.agent()
        self.assertIn("no Docker here", report.summary)
        self.assertIsNotNone(report.error)

    async def test_dry_run_only_looks(self) -> None:
        self.platform_is(restart_changed_by_hand())
        report = await self.agent(dry_run=True)
        self.assertTrue(report.summary.startswith("would ask: Undo"), report)
        self.assertEqual(self.github.runs, {})

    async def test_long_reasons_fit_the_request(self) -> None:
        items = [
            {"resource": f"docker_container.c{i}", "what": "is missing", "cause": c}
            for i in range(20)
            for c in ("by hand", "not applied")
        ]
        self.assertLessEqual(len(reason_for(items)), 300)


@needs_store
class DriftWatchTests(PlatformAgentCase):
    async def watch(self, **options: Any) -> drift.Report:
        return await self.served(
            lambda router: handle_drift(
                self.settings_of(MA), transport=router, **options
            )
        )

    def github_rule(self, changed_: bool, edited: str | None = None) -> None:
        self.bench.scenario("governance", plan=governance_plan(real=changed_))
        self.github.edited = edited or datetime.now(timezone.utc).isoformat()

    async def test_quiet_when_everything_matches(self) -> None:
        self.github.edited = "2026-12-13T15:07:21-08:00"
        report = await self.watch(clock=lambda: time.time() + 30 * 86400)
        self.assertEqual(
            report.summary, "nothing new (governance in sync, platform in sync)"
        )
        self.assertEqual(self.ntfy.messages, [])

    async def test_a_changed_github_rule_is_pushed_once_then_once_it_is_back(
        self,
    ) -> None:
        self.github_rule(True)
        first = await self.watch()
        self.assertIsNone(first.error)
        [push] = self.ntfy.messages
        self.assertEqual(
            push["title"], "Security: GitHub's protection rules were changed"
        )
        self.assertEqual(push["priority"], 4)
        self.assertIn(
            "strict_required_status_checks_policy true, and should have false",
            push["message"],
        )
        self.assertIn("If this wasn't you, change it back now", push["message"])
        self.assertEqual(push["click"], f"https://github.com/{REPO}/settings/rules")
        self.assertTrue(first.summary.startswith("pushed: governance changed"))

        self.assertIn("nothing new", (await self.watch()).summary)
        self.assertEqual(len(self.ntfy.messages), 1)

        self.github_rule(False)  # changed back, which is an edit too
        await self.watch()
        self.assertEqual(len(self.ntfy.messages), 2)
        self.assertTrue(self.ntfy.messages[1]["title"].startswith("Resolved: "))
        self.assertIn("last edited", self.ntfy.messages[1]["message"])
        self.assertIn("nothing new", (await self.watch()).summary)

        # The same change again is news again.
        self.github_rule(True)
        await self.watch(clock=lambda: time.time() + 60)
        self.assertEqual(len(self.ntfy.messages), 3)

    async def test_an_edit_with_nothing_to_show_is_reported(self) -> None:
        """Someone added to the bypass list would look exactly like this."""
        self.github_rule(False)
        await self.watch()
        [push] = self.ntfy.messages
        self.assertEqual(push["title"], "Security: GitHub's merge gate was edited")
        self.assertIn("look at its bypass list", push["message"])
        self.assertIn("nothing new", (await self.watch()).summary)
        self.assertEqual(len(self.ntfy.messages), 1)

    async def test_an_edit_made_while_a_check_runs_is_reported_next_time(self) -> None:
        self.github_rule(False, "2026-12-31T20:00:00Z")
        now = datetime(2026, 12, 31, 20, 0, 30, tzinfo=timezone.utc).timestamp()
        await self.watch(clock=lambda: now)
        self.github_rule(False, "2026-12-31T20:00:20Z")  # before that push went out
        await self.watch(clock=lambda: now + 3600)
        self.assertEqual(len(self.ntfy.messages), 2)

    async def test_what_a_plan_can_fix_is_left_to_the_deployment_agent(self) -> None:
        self.github.edited = "2026-01-01T00:00:00Z"
        self.platform_is(restart_changed_by_hand())
        report = await self.watch()
        self.assertEqual(
            report.summary, "nothing new (governance in sync, platform 1 for a plan)"
        )
        self.assertEqual(self.ntfy.messages, [])

    async def test_an_extra_network_is_pushed_because_no_plan_fixes_it(self) -> None:
        self.github.edited = "2026-01-01T00:00:00Z"
        real = container(
            "grafana",
            network_data=[
                {"network_name": "lmops-monitoring"},
                {"network_name": "lmops-staging"},
            ],
        )
        extra = changed("docker_container.grafana", ["no-op"], real, real)
        self.platform_is({"resource_changes": [extra]})
        await self.watch()
        [push] = self.ntfy.messages
        self.assertEqual(push["title"], "Security: The platform was changed by hand")
        self.assertIn("is also on lmops-staging", push["message"])
        self.assertIn("docker network", push["message"])
        # Something for a plan beside it doesn't make it new.
        blackbox = changed(
            "docker_container.blackbox",
            ["update"],
            container("blackbox", must_run=False),
            container("blackbox"),
        )
        self.platform_is({"resource_changes": [extra, blackbox]})
        self.assertIn("nothing new", (await self.watch()).summary)
        self.platform_is(IN_SYNC)
        await self.watch()
        self.assertEqual(len(self.ntfy.messages), 2)
        self.assertTrue(self.ntfy.messages[1]["title"].startswith("Resolved: "))

    async def test_unknown_is_an_error_and_never_resolved(self) -> None:
        self.github_rule(True)
        await self.watch()
        self.bench.scenario("governance", plan={}, plan_err="Error: 500 from GitHub")
        report = await self.watch()
        self.assertIn("Governance: unknown. Error: 500 from GitHub", report.summary)
        self.assertEqual(len(self.ntfy.messages), 1)
        self.assertEqual(report.states["platform"], "in sync")

    async def test_dry_run_sends_nothing(self) -> None:
        self.github_rule(True)
        report = await self.watch(dry_run=True)
        self.assertTrue(report.summary.startswith("would push: governance changed"))
        self.assertEqual(self.ntfy.messages, [])

    async def test_the_digest_has_a_line(self) -> None:
        self.platform_is(restart_changed_by_hand())
        await self.served(
            lambda router: handle_platform(
                self.settings_of(DA), transport=router, sleep=no_sleep
            )
        )
        found = (await self.iac_service.drift("both")).model_dump()
        line = drift.drift_line(found)
        self.assertIn(
            "Drift: Platform: 1 difference(s): docker_container.grafana", line
        )
        self.assertRegex(line, r"\(asked: apr-[0-9a-f]{12}, plan 1\)")
        self.assertIn("Governance: in sync", line)
        self.assertEqual(_short_target("platform:3"), "platform plan 3")


@needs_store
class EventTests(StoreTestCase):
    def test_the_timers_and_approvals_start_the_right_jobs(self) -> None:
        for event_type, handler, args in (
            ("check_drift", "monitoring-agent", ["--drift"]),
            ("plan_platform", "deployment-agent", ["--platform"]),
            ("monitor_staging", "monitoring-agent", []),
        ):
            with self.subTest(event=event_type):
                self.assertEqual(TYPES[event_type].handler, handler)
                self.assertEqual(TYPES[event_type].sources, frozenset({TIMER}))
                payload = TIMER_PAYLOADS.get(event_type, {})
                self.assertEqual(HANDLERS[handler].args(payload), args)
        decided = {"request_id": "apr-" + "a" * 12, "action": "apply"}
        self.assertEqual(
            HANDLERS["deployment-agent"].args(decided),
            ["--platform", "--request-id", "apr-" + "a" * 12],
        )

    async def test_hourly_checks_with_nothing_new_stay_out_of_the_log(self) -> None:
        outcomes = {
            "check_drift": ("nothing new (in sync)", "pushed: governance changed"),
            "plan_platform": ("nothing to do: it matches", "blocked: git pull first"),
        }
        for event_type, texts in outcomes.items():
            for n, text in enumerate(texts):
                number, _ = await queue.enqueue(
                    self.store, NewEvent(event_type, f"timer:{event_type}:{n}", TIMER)
                )
                await queue.finish(self.store, number, "done", text)
        shown = await queue.recent(self.store, hide_quiet_polls=True)
        self.assertEqual(
            sorted(str(e.outcome) for e in shown),
            ["blocked: git pull first", "pushed: governance changed"],
        )


del PlatformAgentCase  # only its subclasses have tests
