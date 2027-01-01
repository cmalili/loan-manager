"""Item 8: risk scores, approvals bound to fingerprints, and the human-first gate.

Pure parts (risk, titles, the verifier, policy parsing) run anywhere. The
flows through MCP need the ops store (LM_OPS_TEST_STORE_DB, see store_support).
"""

from __future__ import annotations

import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx2
import yaml

from ops.common import deployments
from ops.common.approvals import (
    ACTIONS,
    WORKFLOW,
    ApprovalVerifier,
    Subject,
    branch_list_fingerprint,
    new_request_id,
    parse_title,
    title,
    valid_request_id,
)
from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.guard import WriteGuard
from ops.common.policy import ApprovalSettings, Policy
from ops.common.risk import ChangedFile, assess, level
from ops.console.call import run
from ops.servers.cicd.approvals import ApprovalService
from ops.servers.cicd.server import build_server
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import (
    MASTER_SHA,
    POLICY_FILE,
    REPO,
    ScenarioGitHub,
    iso,
    make_scenario_service,
    running_app,
    write_identities,
)

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
HEAD = "c" * 40
SUBJECT = Subject("merge", "pr:11", HEAD)
SETTINGS = ApprovalSettings(3, 24, ("cmalili",), "staging-approval")
URL = "http://127.0.0.1:18101/mcp"
# PR #11 as it is on GitHub: planted problems for the review agent.
PR_11_FILES = [
    ("backend/alembic/versions/7d1e5c0f9a42_drop_late_charges.py", 21, 0),
    ("backend/app/core/payment_gateway.py", 6, 0),
    ("backend/app/services/late_fees.py", 10, 0),
]


# ---- risk -----------------------------------------------------------------------


class RiskTests(unittest.TestCase):
    def test_pull_request_11_is_high_risk(self) -> None:
        risk = assess(ChangedFile(*f) for f in PR_11_FILES)
        self.assertEqual(risk.score, 7)
        self.assertEqual(risk.level, "high")
        self.assertTrue(risk.needs_approval)
        self.assertEqual(
            [(f.name, f.weight) for f in risk.factors], [("migration", 4), ("money", 3)]
        )
        self.assertEqual(risk.lines_changed, 37)

    def test_each_kind_of_change_counts_once(self) -> None:
        risk = assess(
            [
                ChangedFile("backend/app/services/loan.py"),
                ChangedFile("backend/app/services/payment.py"),
                ChangedFile("backend/app/models/loan.py"),
            ]
        )
        self.assertEqual(risk.score, 3)
        self.assertEqual(len(risk.factors[0].files), 3)

    def test_auth_files_count_as_auth_not_money(self) -> None:
        risk = assess(
            [
                ChangedFile("backend/app/services/auth.py"),
                ChangedFile("backend/app/core/security.py"),
            ]
        )
        self.assertEqual([f.name for f in risk.factors], ["auth"])
        self.assertEqual(risk.score, 3)

    def test_ci_policy_and_terraform(self) -> None:
        risk = assess(
            [
                ChangedFile(".github/workflows/ci.yml"),
                ChangedFile("ops/policy.yaml"),
                ChangedFile("infra/terraform/main.tf"),
            ]
        )
        self.assertEqual([f.name for f in risk.factors], ["ci", "policy", "terraform"])
        self.assertEqual((risk.score, risk.level), (9, "high"))

    def test_docs_and_frontend_are_low_risk(self) -> None:
        risk = assess(
            [
                ChangedFile("docs/ops/approvals.md", 120, 3),
                ChangedFile("frontend/a.tsx"),
            ]
        )
        self.assertEqual(
            (risk.score, risk.level, risk.needs_approval), (0, "low", False)
        )
        # A lookalike path outside the folder doesn't count.
        self.assertEqual(assess([ChangedFile("docs/ops/policy.yaml")]).score, 0)

    def test_size_adds_one(self) -> None:
        many = [ChangedFile(f"docs/page{i}.md", 1, 0) for i in range(21)]
        self.assertEqual(assess(many).score, 1)
        self.assertEqual(assess([ChangedFile("docs/a.md", 400, 101)]).score, 1)
        self.assertEqual(assess([ChangedFile("docs/a.md", 400, 100)]).score, 0)

    def test_levels_and_threshold(self) -> None:
        self.assertEqual(
            [level(s) for s in (0, 2, 3, 5, 6)], ["low"] * 2 + ["medium"] * 2 + ["high"]
        )
        migration = [ChangedFile("backend/alembic/versions/x.py")]
        self.assertFalse(assess(migration, threshold=5).needs_approval)
        self.assertTrue(assess(migration, threshold=4).needs_approval)


# ---- titles and the verifier ----------------------------------------------------


class TitleTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        request_id = new_request_id()
        self.assertTrue(valid_request_id(request_id))
        text = title(request_id, SUBJECT)
        self.assertEqual(text, f"Approval {request_id}: merge pr:11 @ {HEAD}")
        self.assertEqual(parse_title(text), (request_id, SUBJECT))
        run_subject = Subject("rerun_failed_jobs", "run:51", "51:2")
        self.assertEqual(parse_title(title(request_id, run_subject))[1], run_subject)

    def test_anything_else_is_not_an_approval_title(self) -> None:
        good = f"Approval apr-0123456789ab: merge pr:11 @ {HEAD}"
        for text in (
            good + " ",
            "x" + good,
            good.replace("apr-0123456789ab", "apr-0123456789AB"),
            good.replace(HEAD, HEAD[:39]),
            good.replace("pr:11", "pr 11"),
            f"Approval apr-0123456789ab: merge {'b' * 121} @ {HEAD}",
            "CI",
            "",
        ):
            with self.subTest(text=text[:50]):
                self.assertIsNone(parse_title(text))


class WorkflowTests(unittest.TestCase):
    """approval.yml itself. The fake GitHub takes any input; the real one refuses
    a choice that isn't listed (HTTP 422), so cleanups could never be asked for."""

    def setUp(self) -> None:
        text = (Path(__file__).resolve().parents[2] / WORKFLOW).read_text()
        self.workflow = yaml.safe_load(text)

    def test_every_action_can_be_asked_for(self) -> None:
        on = self.workflow[True]  # YAML 1.1 reads the key `on` as true
        options = on["workflow_dispatch"]["inputs"]["action"]["options"]
        self.assertEqual(sorted(options), sorted(ACTIONS))

    def test_its_input_checks_accept_a_cleanup(self) -> None:
        checks = self.workflow["jobs"]["summary"]["steps"][0]["run"]
        patterns = dict(re.findall(r'"\$([A-Z_]+)" =~ (\S+) \]\]', checks))
        given = {
            "REQUEST_ID": new_request_id(),
            "TARGET": "branches:31",
            "FINGERPRINT": branch_list_fingerprint({"feat/x": HEAD}),
        }
        self.assertEqual(set(patterns), set(given))
        for name, value in given.items():
            with self.subTest(name=name):
                self.assertRegex(value, patterns[name])


class Reader:
    """GitHub's answers about one run and its deployment reviews."""

    def __init__(self, run: dict[str, Any], reviews: list[dict[str, Any]]) -> None:
        self.run, self.reviews = run, reviews
        self.paths: list[str] = []

    async def get_json(self, path: str, params: Any = None) -> Any:
        self.paths.append(path)
        return self.reviews if path.endswith("/approvals") else self.run


def approval_run(**changes: Any) -> dict[str, Any]:
    run = {
        "id": 900,
        "path": ".github/workflows/approval.yml",
        "event": "workflow_dispatch",
        "head_branch": "master",
        "actor": {"login": "lm-ops-cicd[bot]"},
        "display_title": title("apr-0123456789ab", SUBJECT),
        "status": "waiting",
        "conclusion": None,
        "created_at": iso(NOW - timedelta(hours=1)),
        "html_url": f"https://github.com/{REPO}/actions/runs/900",
    }
    run.update(changes)
    return run


def review(state: str, login: str = "cmalili", env: str = "staging-approval") -> dict:
    return {"state": state, "user": {"login": login}, "environments": [{"name": env}]}


class VerifierTests(unittest.IsolatedAsyncioTestCase):
    async def verify(self, run: dict[str, Any], reviews: list[dict], subject=SUBJECT):
        reader = Reader(run, reviews)
        verifier = ApprovalVerifier(
            reader,
            repo=REPO,
            app_slug="lm-ops-cicd",
            default_branch="master",
            settings=SETTINGS,
            now=lambda: NOW,
        )
        return await verifier.verify(900, subject)

    async def test_christophers_approval_counts(self) -> None:
        verdict = await self.verify(
            approval_run(status="in_progress"), [review("approved")]
        )
        self.assertTrue(verdict.approved)
        self.assertEqual(verdict.approver, "cmalili")
        self.assertEqual(verdict.expires_at, (NOW + timedelta(hours=23)).isoformat())

    async def test_waiting_until_he_decides(self) -> None:
        verdict = await self.verify(approval_run(), [])
        self.assertEqual(verdict.status, "pending")
        self.assertIn("cmalili", verdict.detail)

    async def test_only_listed_approvers_in_the_environment_count(self) -> None:
        for other in (
            review("approved", login="someone-else"),
            review("approved", env="production"),
        ):
            with self.subTest(other=other):
                self.assertEqual(
                    (await self.verify(approval_run(), [other])).status, "pending"
                )

    async def test_a_rejection_wins(self) -> None:
        verdict = await self.verify(
            approval_run(status="completed", conclusion="failure"),
            [review("approved"), review("rejected")],
        )
        self.assertEqual(verdict.status, "rejected")

    async def test_only_genuine_approval_runs_count(self) -> None:
        cases = {
            "someone else started it": {"actor": {"login": "cmalili"}},
            "another branch": {"head_branch": "feature/fake-approval"},
            "another workflow": {"path": ".github/workflows/ci.yml"},
            "not dispatched": {"event": "push"},
            "another commit": {
                "display_title": title(
                    "apr-0123456789ab", Subject("merge", "pr:11", "d" * 40)
                )
            },
            "another pull request": {
                "display_title": title(
                    "apr-0123456789ab", Subject("merge", "pr:12", HEAD)
                )
            },
        }
        for case, changes in cases.items():
            with self.subTest(case):
                verdict = await self.verify(
                    approval_run(**changes), [review("approved")]
                )
                self.assertEqual(verdict.status, "invalid")
                self.assertFalse(verdict.approved)

    async def test_the_path_may_carry_a_ref(self) -> None:
        run = approval_run(path=".github/workflows/approval.yml@refs/heads/master")
        self.assertTrue((await self.verify(run, [review("approved")])).approved)

    async def test_approvals_expire(self) -> None:
        old = approval_run(created_at=iso(NOW - timedelta(hours=24)))
        verdict = await self.verify(old, [review("approved")])
        self.assertEqual(verdict.status, "expired")
        self.assertFalse(verdict.approved)

    async def test_a_run_that_ended_without_an_approval(self) -> None:
        # The environment had no protection, so the job just ran.
        run = approval_run(status="completed", conclusion="success")
        verdict = await self.verify(run, [])
        self.assertEqual(verdict.status, "invalid")
        self.assertIn("without an approval", verdict.detail)


# ---- policy ---------------------------------------------------------------------

BASE = """
version: 1
identities: {console: operator}
approvals: {risk_threshold: 3, expire_hours: 24, approvers: [cmalili]}
roles:
  operator:
    limits: {writes_per_hour: 5}
    grants:
      cicd:
        tools: %s
"""


class PolicyApprovalTests(unittest.IsolatedAsyncioTestCase):
    def test_repository_policy(self) -> None:
        policy = Policy.from_file(POLICY_FILE)
        self.assertEqual(
            policy.approvals,
            ApprovalSettings(3, 24, ("cmalili",), "staging-approval"),
        )

    async def test_approval_grants_allow_with_an_approval(self) -> None:
        policy = Policy.from_text(
            BASE % '["@read", {name: trigger_pipeline, approval: required}]'
        )
        decision = await policy.decide(
            "console", "cicd", "tools", "trigger_pipeline", read_only=False
        )
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.needs_approval)
        plain = await policy.decide(
            "console", "cicd", "tools", "get_run_logs", read_only=True
        )
        self.assertFalse(plain.needs_approval)

    async def test_a_plain_grant_wins_over_an_approval_grant(self) -> None:
        policy = Policy.from_text(
            BASE % "[trigger_pipeline, {name: trigger_pipeline, approval: required}]"
        )
        decision = await policy.decide(
            "console", "cicd", "tools", "trigger_pipeline", read_only=False
        )
        self.assertEqual((decision.allowed, decision.needs_approval), (True, False))

    def test_bad_approval_settings_are_refused(self) -> None:
        bad = {
            "approval on @read": BASE % '[{name: "@read", approval: required}]',
            "approval: yes": BASE % "[{name: trigger_pipeline, approval: yes}]",
            "threshold 0": (BASE % "[get_run_logs]").replace(
                "risk_threshold: 3", "risk_threshold: 0"
            ),
            "a week and a day": (BASE % "[get_run_logs]").replace(
                "expire_hours: 24", "expire_hours: 169"
            ),
            "unknown key": (BASE % "[get_run_logs]").replace(
                "approvers:", "approverz:"
            ),
            "bad login": (BASE % "[get_run_logs]").replace(
                "[cmalili]", '["not a login!"]'
            ),
        }
        for case, text in bad.items():
            with self.subTest(case):
                with self.assertRaises(ValueError):
                    Policy.from_text(text)

    def test_no_approvers_means_nothing_can_be_approved(self) -> None:
        text = (BASE % "[get_run_logs]").replace(", approvers: [cmalili]", "")
        self.assertEqual(Policy.from_text(text).approvals.approvers, ())


# ---- the flows, through MCP, with the ops store ---------------------------------


@needs_store
class ApprovalFlowTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = Path(self._tmp.name)
        names = [
            "operator-console",
            "deployment-agent-staging",
            "monitoring-agent-staging",
        ]
        self.keys = write_identities(tmp, names)
        self.audit = AuditLog(tmp / "audit", "cicd")
        policy = Policy.from_file(POLICY_FILE)
        self.github = ScenarioGitHub()
        self.github.branches.update({"master": MASTER_SHA, "feature/x": "d" * 40})
        self.github.add_pull(11, sha=HEAD, files=PR_11_FILES)
        self.service = make_scenario_service(self.github)
        self.server = build_server(
            self.service,
            verifier=KeyVerifier(load_identities(tmp / "identities.json")),
            audit=self.audit,
            policy=lambda: policy,
            guard=WriteGuard(self.store, "cicd", lambda: policy),
            approvals=ApprovalService(
                self.service, self.store, lambda: policy, "lm-ops-cicd"
            ),
        )

    async def asyncTearDown(self) -> None:
        self.audit.close()
        await self.service.github.aclose()
        await super().asyncTearDown()

    async def call(self, app, who: str, tool: str, **arguments):
        return await run(
            URL,
            self.keys[who],
            "call",
            tool,
            arguments,
            transport=httpx2.ASGITransport(app=app),
        )

    def dispatches(self, workflow: str) -> list[Any]:
        return [
            body
            for method, path, body in self.github.writes
            if method == "POST" and path == f"actions/workflows/{workflow}/dispatches"
        ]

    async def test_operator_writes_need_an_approval_for_the_exact_commit(self) -> None:
        trigger = {"branch": "feature/x", "reason": "rerun CI for the demo"}
        async with running_app(self.server) as app:
            code, out = await self.call(
                app, "operator-console", "trigger_pipeline", **trigger
            )
            self.assertEqual((code, out["error"]["code"]), (1, "APPROVAL_REQUIRED"))
            self.assertIn("none was requested", out["error"]["message"])

            code, asked = await self.call(
                app,
                "operator-console",
                "request_approval",
                action="trigger_pipeline",
                target="feature/x",
                reason="start CI on feature/x",
            )
            self.assertEqual(code, 0)
            self.assertEqual(
                (asked["status"], asked["fingerprint"]), ("pending", "d" * 40)
            )
            run_id = int(asked["url"].rsplit("/", 1)[-1])

            code, out = await self.call(
                app, "operator-console", "trigger_pipeline", **trigger
            )
            self.assertEqual(out["error"]["code"], "APPROVAL_REQUIRED")
            self.assertIn("pending", out["error"]["message"])
            self.assertEqual(self.dispatches("ci.yml"), [])

            self.github.review(run_id, "approved")
            # A frozen call doesn't use up the approval.
            await self.store.set_freeze(True, "test", "tester")
            code, out = await self.call(
                app, "operator-console", "trigger_pipeline", **trigger
            )
            self.assertEqual(out["error"]["code"], "FROZEN")
            await self.store.set_freeze(False, "test over", "tester")

            code, started = await self.call(
                app, "operator-console", "trigger_pipeline", **trigger
            )
            self.assertEqual(code, 0)
            self.assertTrue(started["performed"])
            self.assertEqual(
                self.dispatches("ci.yml"),
                [{"ref": "feature/x", "return_run_details": True}],
            )

            code, out = await self.call(
                app, "operator-console", "trigger_pipeline", **trigger
            )
            self.assertEqual(out["error"]["code"], "APPROVAL_REQUIRED")
            self.assertIn("already used", out["error"]["message"])

            code, status = await self.call(
                app,
                "operator-console",
                "check_approval",
                request_id=asked["request_id"],
            )
            self.assertEqual(status["status"], "used")
            self.assertIn("operator-console", status["detail"])

            self.github.branches["feature/x"] = "e" * 40  # a new commit
            code, out = await self.call(
                app, "operator-console", "trigger_pipeline", **trigger
            )
            self.assertEqual(out["error"]["code"], "APPROVAL_REQUIRED")
            self.assertEqual(out["error"]["context"]["fingerprint"], "e" * 40)
        self.assertEqual(len(self.dispatches("ci.yml")), 1)
        refusals = [
            line
            for line in map(json.loads, self.audit.path.read_text().splitlines())
            if line.get("target") == "trigger_pipeline"
        ]
        self.assertEqual(
            [(r["outcome"], r["error_code"]) for r in refusals],
            [
                ("refused", "APPROVAL_REQUIRED"),
                ("refused", "APPROVAL_REQUIRED"),
                ("refused", "FROZEN"),
                ("ok", None),
                ("refused", "APPROVAL_REQUIRED"),
                ("refused", "APPROVAL_REQUIRED"),
            ],
        )

    async def test_merge_request_shows_the_risk_and_the_fingerprint(self) -> None:
        async with running_app(self.server) as app:
            code, risk = await self.call(
                app, "operator-console", "assess_change_risk", pr=11
            )
            self.assertEqual(code, 0)
            self.assertEqual(
                (risk["score"], risk["level"], risk["head_sha"]), (7, "high", HEAD)
            )
            self.assertTrue(risk["needs_approval"])
            self.assertEqual(risk["ci_state"], "none")

            code, asked = await self.call(
                app,
                "operator-console",
                "request_approval",
                action="merge",
                target="pr:11",
                reason="Item 8 demo <b>@cmalili</b>",
            )
            self.assertEqual(code, 0)
            again_code, again = await self.call(
                app,
                "operator-console",
                "request_approval",
                action="merge",
                target="pr:11",
                reason="asking twice",
            )
        self.assertTrue(asked["performed"])
        self.assertEqual(asked["risk"]["score"], 7)
        self.assertEqual((again_code, again["performed"]), (0, False))
        self.assertEqual(again["request_id"], asked["request_id"])
        [body] = self.dispatches("approval.yml")
        self.assertEqual(body["ref"], "master")
        self.assertTrue(body["return_run_details"])
        inputs = body["inputs"]
        self.assertEqual(
            {k: inputs[k] for k in ("request_id", "action", "target", "fingerprint")},
            {
                "request_id": asked["request_id"],
                "action": "merge",
                "target": "pr:11",
                "fingerprint": HEAD,
            },
        )
        summary = inputs["summary"]
        self.assertIn("**7 (high)**", summary)
        self.assertIn("| migration | 4 |", summary)
        self.assertIn(f"`{HEAD}`", summary)
        self.assertNotIn("<b>", summary)  # the reason is defused
        self.assertNotIn("@cmalili", summary)
        [approval_run] = self.github.approval_runs()
        self.assertEqual(
            approval_run["display_title"],
            title(asked["request_id"], Subject("merge", "pr:11", HEAD)),
        )

    async def test_a_new_commit_replaces_the_waiting_request(self) -> None:
        async with running_app(self.server) as app:
            _, first = await self.call(
                app,
                "operator-console",
                "request_approval",
                action="merge",
                target="pr:11",
                reason="first",
            )
            self.github.pulls[11]["head"]["sha"] = "f" * 40
            _, second = await self.call(
                app,
                "operator-console",
                "request_approval",
                action="merge",
                target="pr:11",
                reason="second",
            )
            _, old = await self.call(
                app,
                "operator-console",
                "check_approval",
                request_id=first["request_id"],
            )
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.assertEqual(second["fingerprint"], "f" * 40)
        self.assertIn("Cancelled 1 older request", second["message"])
        self.assertEqual(old["status"], "invalid")

    async def test_check_approval_reports_rejections_expiry_and_forgeries(self) -> None:
        async with running_app(self.server) as app:
            _, asked = await self.call(
                app,
                "operator-console",
                "request_approval",
                action="merge",
                target="pr:11",
                reason="demo",
            )
            run_id = int(asked["url"].rsplit("/", 1)[-1])

            async def status() -> dict:
                _, out = await self.call(
                    app,
                    "deployment-agent-staging",
                    "check_approval",
                    request_id=asked["request_id"],
                )
                return out

            self.assertEqual((await status())["status"], "pending")
            self.github.runs[run_id]["actor"] = {"login": "cmalili"}
            self.assertEqual((await status())["status"], "invalid")
            self.github.runs[run_id]["actor"] = {"login": "lm-ops-cicd[bot]"}
            self.github.runs[run_id]["created_at"] = iso(
                datetime.now(timezone.utc) - timedelta(hours=25)
            )
            self.assertEqual((await status())["status"], "expired")
            self.github.runs[run_id]["created_at"] = iso(datetime.now(timezone.utc))
            self.github.review(run_id, "rejected")
            rejected = await status()
            code, missing = await self.call(
                app, "operator-console", "check_approval", request_id="apr-000000000000"
            )
        self.assertEqual(
            (rejected["status"], rejected["approver"]), ("rejected", "cmalili")
        )
        self.assertEqual((code, missing["error"]["code"]), (1, "NOT_FOUND"))

    async def test_list_approvals_shows_what_waits_for_christopher(self) -> None:
        """Item 12b: the monitoring agent pushes pending requests from this list."""
        async with running_app(self.server) as app:
            code, empty = await self.call(
                app, "monitoring-agent-staging", "list_approvals"
            )
            self.assertEqual(
                (code, empty["summary"]), (0, "No approval requests in the last 24 h.")
            )
            _, merge = await self.call(
                app,
                "operator-console",
                "request_approval",
                action="merge",
                target="pr:11",
                reason="demo",
            )
            _, trigger = await self.call(
                app,
                "operator-console",
                "request_approval",
                action="trigger_pipeline",
                target="feature/x",
                reason="demo",
            )
            self.github.review(int(merge["url"].rsplit("/", 1)[-1]), "approved")
            code, listed = await self.call(
                app, "monitoring-agent-staging", "list_approvals", hours=2
            )
        self.assertEqual(code, 0, listed)
        self.assertEqual(
            [(r["request_id"], r["status"]) for r in listed["requests"]],
            [(trigger["request_id"], "pending"), (merge["request_id"], "approved")],
        )
        self.assertEqual(listed["counts"], {"approved": 1, "pending": 1})
        self.assertEqual(
            listed["summary"],
            "2 request(s) in the last 2 h: 1 approved, 1 pending. Waiting for "
            f"Christopher: {trigger['request_id']} (trigger_pipeline feature/x, asked "
            "by operator-console).",
        )
        pending = listed["requests"][0]
        self.assertEqual(pending["requested_by"], "operator-console")
        self.assertEqual(pending["url"], trigger["url"])

    async def test_a_rejection_stands_until_something_changes(self) -> None:
        ask = {"action": "merge", "target": "pr:11", "reason": "please"}
        async with running_app(self.server) as app:
            _, first = await self.call(
                app, "operator-console", "request_approval", **ask
            )
            self.github.review(int(first["url"].rsplit("/", 1)[-1]), "rejected")
            _, again = await self.call(
                app, "operator-console", "request_approval", **ask
            )
            self.github.pulls[11]["head"]["sha"] = "f" * 40
            _, after_fix = await self.call(
                app, "operator-console", "request_approval", **ask
            )
        self.assertEqual((again["performed"], again["status"]), (False, "rejected"))
        self.assertEqual(again["request_id"], first["request_id"])
        self.assertIn("needs a new commit", again["message"])
        self.assertTrue(after_fix["performed"])
        self.assertEqual(len(self.dispatches("approval.yml")), 2)

    async def deployed(self, sha: str) -> None:
        """Staging runs `sha` (item 10a's containers server records deployments)."""
        found = await deployments.start(
            self.store,
            kind="deploy",
            sha=sha,
            previous_sha=None,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )
        assert found is not None
        await deployments.finish(self.store, found, "succeeded", None)

    async def ask(self, app, action: str, sha: str) -> tuple[int, Any]:
        return await self.call(
            app,
            "deployment-agent-staging",
            "request_approval",
            action=action,
            target=f"commit:{sha}",
            reason="item 10a",
        )

    async def test_deploy_requests_show_the_risk_against_the_deployed_commit(
        self,
    ) -> None:
        later = "e" * 40
        for sha in (HEAD, later):
            self.github.commits[sha] = {"sha": sha}
        self.github.compare[f"{HEAD}...{later}"] = [
            {"filename": name, "additions": added, "deletions": removed}
            for name, added, removed in PR_11_FILES
        ]
        async with running_app(self.server) as app:
            code, first = await self.ask(app, "deploy", HEAD)
            self.assertEqual(code, 0, first)
            await self.deployed(HEAD)
            code, second = await self.ask(app, "deploy", later)
            self.assertEqual(code, 0, second)
            bad_code, bad = await self.call(
                app,
                "deployment-agent-staging",
                "request_approval",
                action="deploy",
                target="pr:11",
                reason="wrong target",
            )
        first_inputs, second_inputs = (
            body["inputs"] for body in self.dispatches("approval.yml")
        )
        self.assertEqual(first["risk"], None)
        self.assertEqual(first_inputs["fingerprint"], HEAD)
        self.assertIn("nothing yet: a first deploy", first_inputs["summary"])
        self.assertEqual(
            (second["risk"]["score"], second["risk"]["level"]), (7, "high")
        )
        self.assertIn(f"| Deployed now | `{HEAD}` |", second_inputs["summary"])
        self.assertIn("**7 (high)**", second_inputs["summary"])
        self.assertEqual(second_inputs["target"], f"commit:{later}")
        self.assertEqual((bad_code, bad["error"]["code"]), (1, "INVALID_INPUT"))

    async def test_rollback_requests_say_what_they_undo(self) -> None:
        later = "e" * 40
        for sha in (HEAD, later):
            self.github.commits[sha] = {"sha": sha}
        self.github.compare[f"{later}...{HEAD}"] = []
        self.github.compare_status[f"{later}...{HEAD}"] = "behind"
        self.github.compare[f"{HEAD}...{later}"] = [
            {"filename": PR_11_FILES[0][0], "additions": 21, "deletions": 0}
        ]
        await self.deployed(later)
        async with running_app(self.server) as app:
            code, asked = await self.ask(app, "rollback", HEAD)
        self.assertEqual(code, 0, asked)
        [body] = self.dispatches("approval.yml")
        self.assertEqual(body["inputs"]["action"], "rollback")
        self.assertIn("back to an older commit", body["inputs"]["summary"])
        self.assertIn("| migration | 4 |", body["inputs"]["summary"])

    async def test_only_roles_that_hold_it_may_ask(self) -> None:
        async with running_app(self.server) as app:
            code, out = await self.call(
                app,
                "monitoring-agent-staging",
                "request_approval",
                action="merge",
                target="pr:11",
                reason="sneaky",
            )
        self.assertEqual((code, out["error"]["code"]), (1, "PERMISSION_DENIED"))
        self.assertEqual(self.dispatches("approval.yml"), [])

    async def test_log_audit_event_records_the_decision(self) -> None:
        async with running_app(self.server) as app:
            code, note = await self.call(
                app,
                "deployment-agent-staging",
                "log_audit_event",
                kind="decision",
                summary="Not deploying 3f349fe: risk 7 needs Christopher's approval.",
                ref="pr:11",
            )
            await self.store.set_freeze(True, "test", "tester")
            frozen_code, frozen = await self.call(
                app,
                "deployment-agent-staging",
                "log_audit_event",
                kind="note",
                summary="during the freeze",
            )
        self.assertEqual(code, 0)
        self.assertTrue(note["recorded"])
        self.assertEqual((frozen_code, frozen["error"]["code"]), (1, "FROZEN"))
        lines = [json.loads(line) for line in self.audit.path.read_text().splitlines()]
        [recorded] = [
            line
            for line in lines
            if line.get("target") == "log_audit_event" and line["outcome"] == "ok"
        ]
        self.assertEqual(recorded["correlation_id"], note["correlation_id"])
        self.assertEqual(recorded["arguments"]["ref"], "pr:11")
        self.assertIn("risk 7", recorded["arguments"]["summary"])


if __name__ == "__main__":
    unittest.main()
