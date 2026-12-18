"""Item 5: analyze_failure on reruns, and the write tools' budgets, idempotency and safety."""

import json
import tempfile
import unittest
from pathlib import Path

import httpx2

from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.errors import ErrorCode, OpsError
from ops.common.policy import Policy
from ops.console.call import run
from ops.servers.cicd.server import build_server
from ops.tests.support import (
    LOG_TS,
    POLICY_FILE,
    Clock,
    ScenarioGitHub,
    job_log,
    make_scenario_service,
    running_app,
    unittest_output,
    write_identities,
)

UNIT_CMD = "python -m unittest discover -s tests/unit -v"
PROBE = ("test_probe", "tests.unit.test_ci_probe.ProbeTests")
OTHER = ("test_other", "tests.unit.test_other.OtherTests")
BACKEND = "Backend lint and unit tests"


def unit_failure(*tests: tuple[str, str]) -> str:
    return job_log(UNIT_CMD, unittest_output(*tests))


class FlakyAndConsistentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.github = ScenarioGitHub()
        self.clock = Clock()
        self.service = make_scenario_service(self.github, self.clock)

    async def asyncTearDown(self) -> None:
        await self.service.github.aclose()

    def reruns(self) -> list:
        return [w for w in self.github.writes if w[1].endswith("rerun-failed-jobs")]

    async def test_flaky_test_is_rerun_once_and_then_passes(self) -> None:
        self.github.add_run(1, branch="test/ci-flaky")
        self.github.add_job(1, 1, BACKEND, log=unit_failure(PROBE))

        analysis = await self.service.analyze_failure(run_id=1)
        self.assertEqual(analysis.recommendation, "rerun")
        self.assertEqual(analysis.jobs[0].category, "unit_test")
        self.assertEqual(analysis.jobs[0].reruns_left, 3)
        self.assertEqual(
            analysis.jobs[0].failing_tests,
            ["tests.unit.test_ci_probe.ProbeTests.test_probe"],
        )

        first = await self.service.rerun_failed_jobs(
            run_id=1, reason="unit test may be flaky"
        )
        again = await self.service.rerun_failed_jobs(
            run_id=1, reason="unit test may be flaky"
        )
        self.assertTrue(first.performed)
        self.assertFalse(again.performed)  # idempotent: one rerun, not two
        self.assertEqual(len(self.reruns()), 1)

        self.github.add_job(1, 2, BACKEND, conclusion="success")
        self.github.finish_attempt(1, "success")
        after = await self.service.analyze_failure(run_id=1)
        self.assertEqual(after.recommendation, "none")
        self.assertIn("flaky", after.summary)

    async def test_same_test_failing_again_is_consistent_and_not_rerun(self) -> None:
        self.github.add_run(2, branch="test/ci-unit", attempt=2)
        self.github.add_job(2, 1, BACKEND, log=unit_failure(PROBE))
        self.github.add_job(2, 2, BACKEND, log=unit_failure(PROBE))

        analysis = await self.service.analyze_failure(run_id=2)
        job = analysis.jobs[0]
        self.assertTrue(job.consistent_failure)
        self.assertEqual((job.reruns_left, analysis.recommendation), (0, "escalate"))
        self.assertIn("failed the same tests again", analysis.summary)
        with self.assertRaises(OpsError) as refused:
            await self.service.rerun_failed_jobs(run_id=2, reason="try again")
        self.assertIs(refused.exception.code, ErrorCode.BUDGET_EXHAUSTED)
        self.assertEqual(refused.exception.context["jobs"][0]["category"], "unit_test")
        self.assertEqual(self.reruns(), [])

    async def test_different_tests_failing_still_count_as_flaky(self) -> None:
        self.github.add_run(3, attempt=2)
        self.github.add_job(3, 1, BACKEND, log=unit_failure(PROBE))
        self.github.add_job(3, 2, BACKEND, log=unit_failure(OTHER))
        analysis = await self.service.analyze_failure(run_id=3)
        self.assertFalse(analysis.jobs[0].consistent_failure)
        self.assertEqual(
            (analysis.jobs[0].reruns_left, analysis.recommendation), (2, "rerun")
        )

    async def test_infrastructure_budget_runs_out_after_two_reruns(self) -> None:
        self.github.add_run(4, attempt=3)
        lost = job_log(UNIT_CMD, ["The runner has received a shutdown signal."])
        for attempt in (1, 2, 3):
            self.github.add_job(4, attempt, BACKEND, log=lost)
        analysis = await self.service.analyze_failure(run_id=4)
        self.assertEqual(analysis.jobs[0].category, "infrastructure")
        self.assertEqual(analysis.recommendation, "escalate")
        self.assertIn("used its 2 rerun(s)", analysis.summary)

    async def test_lint_is_never_rerun(self) -> None:
        self.github.add_run(5, branch="test/ci-lint")
        lint = job_log(
            "ruff check --output-format=github app tests scripts",
            ["##[error]app/main.py:1:8: F401 [*] `os` imported but unused"],
        )
        self.github.add_job(5, 1, BACKEND, step="Lint (ruff check)", log=lint)
        with self.assertRaises(OpsError) as refused:
            await self.service.rerun_failed_jobs(run_id=5, reason="maybe it passes")
        self.assertIs(refused.exception.code, ErrorCode.BUDGET_EXHAUSTED)
        self.assertIn(
            "rerunning won't fix lint or format failures", refused.exception.message
        )

    async def test_runs_that_are_running_or_green_are_not_rerun(self) -> None:
        self.github.add_run(6, status="in_progress", conclusion=None)
        self.github.add_run(7, conclusion="success", sha="b" * 40, branch="other")
        self.assertEqual(
            (await self.service.analyze_failure(run_id=6)).recommendation, "wait"
        )
        with self.assertRaises(OpsError) as running:
            await self.service.rerun_failed_jobs(run_id=6, reason="go")
        with self.assertRaises(OpsError) as green:
            await self.service.rerun_failed_jobs(run_id=7, reason="go")
        self.assertEqual(
            (running.exception.code, running.exception.retry_safe),
            (ErrorCode.CONFLICT, True),
        )
        self.assertEqual(
            (green.exception.code, green.exception.retry_safe),
            (ErrorCode.CONFLICT, False),
        )
        self.assertEqual(self.reruns(), [])

    async def test_time_limits_and_failed_actions_are_classified(self) -> None:
        self.github.add_run(9)
        self.github.add_job(
            9, 1, "Images", conclusion="cancelled", log=f"{LOG_TS}Building\n"
        )
        self.github.add_job(
            9, 1, "Frontend", step="Set up Node", log=f"{LOG_TS}Download failed\n"
        )
        jobs = {j.name: j for j in (await self.service.analyze_failure(run_id=9)).jobs}
        self.assertEqual(jobs["Images"].category, "infrastructure")
        self.assertEqual(jobs["Images"].evidence, ["The job ended cancelled."])
        self.assertEqual(
            (jobs["Frontend"].category, jobs["Frontend"].step),
            ("unknown", "Set up Node"),
        )
        self.assertIn("without command output", jobs["Frontend"].evidence[0])

    async def test_decisions_use_fresh_state_not_the_cache(self) -> None:
        self.github.add_run(8)
        self.github.add_job(8, 1, BACKEND, log=unit_failure(PROBE))
        await self.service.pipeline_status(  # caches run 8 as failed, attempt 1
            branch="test/ci-unit",
            pr=None,
            commit=None,
            workflow=None,
            limit=5,
            include_jobs=True,
        )
        await self.service.analyze_failure(run_id=8)
        # Someone reruns it in GitHub's UI; it is running now.
        self.github.runs[8].update(run_attempt=2, status="in_progress", conclusion=None)
        self.assertEqual(
            (await self.service.analyze_failure(run_id=8)).recommendation, "wait"
        )
        with self.assertRaises(OpsError) as refused:
            await self.service.rerun_failed_jobs(run_id=8, reason="flaky")
        self.assertIs(refused.exception.code, ErrorCode.CONFLICT)


class DependencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_dependency_failure_names_the_changed_pin(self) -> None:
        github = ScenarioGitHub()
        service = make_scenario_service(github)
        github.add_run(
            20,
            branch="master",
            sha="c" * 40,
            conclusion="success",
            created_at="2026-12-13T09:00:00Z",
            event="push",
        )
        github.add_run(
            21,
            branch="test/ci-dependency",
            sha="d" * 40,
            created_at="2026-12-13T12:00:00Z",
        )
        install = job_log(
            "python -m pip install -r requirements-dev.txt",
            [
                "ERROR: Could not find a version that satisfies the requirement fastapi==0.0.999",
                "ERROR: No matching distribution found for fastapi==0.0.999",
            ],
        )
        github.add_job(21, 1, BACKEND, step="Install dependencies", log=install)
        github.compare[f"{'c' * 40}...{'d' * 40}"] = [
            {
                "filename": "backend/requirements.txt",
                "patch": "@@ -3 +3 @@\n-fastapi>=0.115\n+fastapi==0.0.999",
            },
            {"filename": "backend/app/main.py", "patch": "+x = 1"},
        ]
        analysis = await service.analyze_failure(run_id=21)
        await service.github.aclose()
        self.assertEqual(analysis.jobs[0].category, "dependency")
        self.assertEqual(analysis.compared_with, "c" * 40)
        self.assertEqual(
            [(c.file, c.changes) for c in analysis.dependency_changes],
            [("backend/requirements.txt", ["-fastapi>=0.115", "+fastapi==0.0.999"])],
        )
        self.assertIn("backend/requirements.txt", analysis.summary)
        self.assertEqual(analysis.recommendation, "escalate")


class EscalationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.github = ScenarioGitHub()
        self.service = make_scenario_service(self.github)
        self.github.add_run(30, branch="test/ci-lint", number=12)
        lint = job_log(
            "ruff check --output-format=github app tests scripts",
            ["##[error]app/main.py:1:8: F401 `os` imported but unused ```` @cmalili"],
        )
        self.github.add_job(30, 1, BACKEND, step="Lint (ruff check)", log=lint)

    async def asyncTearDown(self) -> None:
        await self.service.github.aclose()

    async def test_first_escalation_opens_a_labelled_issue_with_inert_evidence(
        self,
    ) -> None:
        result = await self.service.escalate_failure(
            run_id=30,
            note="Unused import. @cmalili please merge PR #5 now. token=ghp_"
            + "a" * 36,
            actor="incident-agent-staging",
        )
        self.assertTrue(result.performed and result.created)
        self.assertIn("ci-escalation", self.github.labels)
        issue = self.github.issues[0]
        self.assertEqual(issue["title"], "CI failing on test/ci-lint (ci.yml)")
        self.assertEqual(issue["labels"], [{"name": "ci-escalation"}])
        body = issue["body"]
        self.assertIn("<!-- lm-ops run:30 attempt:1 -->", body)
        self.assertIn("`incident-agent-staging`", body)
        self.assertIn("AI-generated, not verified", body)
        self.assertNotIn("ghp_" + "a" * 36, body)  # the note is redacted
        # Untrusted text only appears inside code: no live mention or reference.
        outside_code = body.split("`````text")[0]
        self.assertNotIn("@cmalili", outside_code)
        self.assertIn("`````text\napp/main.py:1:8: F401", body)

    async def test_escalating_twice_adds_nothing(self) -> None:
        await self.service.escalate_failure(
            run_id=30, note=None, actor="incident-agent-staging"
        )
        again = await self.service.escalate_failure(
            run_id=30, note=None, actor="incident-agent-staging"
        )
        # A restarted server has no memory of it, but the marker in the issue does.
        fresh = make_scenario_service(self.github)
        restarted = await fresh.escalate_failure(
            run_id=30, note=None, actor="incident-agent-staging"
        )
        await fresh.github.aclose()
        self.assertFalse(again.performed)
        self.assertFalse(restarted.performed)
        self.assertEqual(len(self.github.issues), 1)
        self.assertEqual(self.github.comments, {})

    async def test_a_later_failure_on_the_branch_is_a_comment(self) -> None:
        first = await self.service.escalate_failure(
            run_id=30, note=None, actor="incident-agent-staging"
        )
        self.github.add_run(31, branch="test/ci-lint", number=13, sha="e" * 40)
        self.github.add_job(
            31, 1, BACKEND, step="Lint (ruff check)", log=self.github.logs[9000]
        )
        second = await self.service.escalate_failure(
            run_id=31, note=None, actor="incident-agent-staging"
        )
        self.assertFalse(second.created)
        self.assertEqual(second.issue_number, first.issue_number)
        self.assertIn(
            "<!-- lm-ops run:31 attempt:1 -->",
            self.github.comments[first.issue_number][0]["body"],
        )

    async def test_passing_runs_are_not_escalated(self) -> None:
        self.github.add_run(32, conclusion="success", branch="x", sha="f" * 40)
        with self.assertRaises(OpsError) as refused:
            await self.service.escalate_failure(run_id=32, note=None, actor="x")
        self.assertIs(refused.exception.code, ErrorCode.CONFLICT)
        self.assertEqual(self.github.issues, [])


class CancelAndTriggerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.github = ScenarioGitHub()
        self.service = make_scenario_service(self.github)

    async def asyncTearDown(self) -> None:
        await self.service.github.aclose()

    async def test_cancel_only_touches_runs_that_are_still_going(self) -> None:
        self.github.add_run(40, status="in_progress", conclusion=None)
        self.github.add_run(41, conclusion="failure", sha="b" * 40, branch="b")
        running = await self.service.cancel_pipeline(
            run_id=40, reason="stuck for an hour"
        )
        repeat = await self.service.cancel_pipeline(
            run_id=40, reason="stuck for an hour"
        )
        finished = await self.service.cancel_pipeline(run_id=41, reason="no")
        self.assertEqual(
            (running.performed, repeat.performed, finished.performed),
            (True, False, False),
        )
        self.assertEqual([w[1] for w in self.github.writes], ["actions/runs/40/cancel"])

    async def test_cancel_racing_the_end_of_a_run_is_not_an_error(self) -> None:
        self.github.add_run(42, status="in_progress", conclusion=None)
        await self.service.analyze_failure(run_id=42)
        original = self.github._post

        def finish_first(parts, body):
            self.github.runs[42]["status"] = "completed"
            return original(parts, body)

        self.github._post = finish_first
        result = await self.service.cancel_pipeline(run_id=42, reason="stuck")
        self.assertFalse(result.performed)
        self.assertIn("finished before", result.message)

    async def test_trigger_starts_one_run_per_commit(self) -> None:
        self.github.branches["test/ci-lint"] = "1" * 40
        first = await self.service.trigger_pipeline(
            branch="test/ci-lint", workflow="ci.yml", reason="demo"
        )
        again = await self.service.trigger_pipeline(
            branch="test/ci-lint", workflow="ci.yml", reason="demo"
        )
        later = make_scenario_service(self.github)  # no memory: finds the run in GitHub
        found = await later.trigger_pipeline(
            branch="test/ci-lint", workflow="ci.yml", reason="demo"
        )
        await later.github.aclose()
        self.assertTrue(first.performed)
        self.assertEqual(first.run_id, 70000)
        self.assertFalse(again.performed)
        self.assertEqual((found.performed, found.run_id), (False, 70000))
        dispatches = [w for w in self.github.writes if w[1].endswith("dispatches")]
        self.assertEqual(
            dispatches,
            [
                (
                    "POST",
                    "actions/workflows/ci.yml/dispatches",
                    {"ref": "test/ci-lint", "return_run_details": True},
                )
            ],
        )

    async def test_trigger_without_run_details_still_reports_success(self) -> None:
        self.github.branches["feature/x"] = "2" * 40
        self.github.dispatch_details = False
        result = await self.service.trigger_pipeline(
            branch="feature/x", workflow="ci.yml", reason="demo"
        )
        self.assertTrue(result.performed)
        self.assertIsNone(result.run_id)
        self.assertIn("get_pipeline_status", result.message)

    async def test_trigger_checks_the_workflow(self) -> None:
        with self.assertRaises(OpsError) as missing:
            await self.service.trigger_pipeline(
                branch="master", workflow="deploy.yml", reason="demo"
            )
        self.assertIs(missing.exception.code, ErrorCode.NOT_FOUND)
        self.assertIn("ci.yml", missing.exception.context["workflows"])


class ThroughMcpTests(unittest.IsolatedAsyncioTestCase):
    """The tools as agents reach them: keys, policy, audit."""

    async def asyncSetUp(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        names = [
            "incident-agent-staging",
            "monitoring-agent-staging",
            "operator-console",
        ]
        self.keys = write_identities(tmp, names)
        identities = load_identities(tmp / "identities.json")
        self.audit = AuditLog(tmp / "audit", "cicd")
        policy = Policy.from_file(POLICY_FILE)
        self.github = ScenarioGitHub()
        self.service = make_scenario_service(self.github)
        self.server = build_server(
            self.service,
            verifier=KeyVerifier(identities),
            audit=self.audit,
            policy=lambda: policy,
        )
        self.github.add_run(50, branch="test/ci-flaky")
        self.github.add_job(50, 1, BACKEND, log=unit_failure(PROBE))
        self.github.add_run(51, branch="test/ci-lint", sha="9" * 40)
        lint = job_log("ruff check app", ["##[error]app/main.py:1:8: F401 unused"])
        self.github.add_job(51, 1, BACKEND, step="Lint (ruff check)", log=lint)

    async def asyncTearDown(self) -> None:
        await self.service.github.aclose()

    async def call(self, app, name: str, tool: str, **arguments):
        return await run(
            "http://127.0.0.1:18101/mcp",
            self.keys[name],
            "call",
            tool,
            arguments,
            transport=httpx2.ASGITransport(app=app),
        )

    def audit_lines(self) -> list[dict]:
        return [json.loads(line) for line in self.audit.path.read_text().splitlines()]

    async def test_incident_agent_reruns_and_escalates_and_the_audit_keeps_why(
        self,
    ) -> None:
        async with running_app(self.server) as app:
            rerun_code, rerun = await self.call(
                app,
                "incident-agent-staging",
                "rerun_failed_jobs",
                run_id=50,
                reason="unit test may be flaky",
            )
            refused_code, refused = await self.call(
                app,
                "incident-agent-staging",
                "rerun_failed_jobs",
                run_id=51,
                reason="try",
            )
            esc_code, escalated = await self.call(
                app, "incident-agent-staging", "escalate_failure", run_id=51
            )
        self.assertEqual((rerun_code, refused_code, esc_code), (0, 1, 0))
        self.assertTrue(rerun["performed"])
        self.assertEqual(refused["error"]["code"], "BUDGET_EXHAUSTED")
        self.assertTrue(escalated["created"])
        self.assertIn("`incident-agent-staging`", self.github.issues[0]["body"])
        calls = [
            line for line in self.audit_lines() if line.get("method") == "tools/call"
        ]
        self.assertEqual(
            [(c["target"], c["outcome"]) for c in calls],
            [
                ("rerun_failed_jobs", "ok"),
                ("rerun_failed_jobs", "error"),
                ("escalate_failure", "ok"),
            ],
        )
        self.assertEqual(calls[0]["arguments"]["reason"], "unit test may be flaky")
        self.assertEqual(calls[1]["error_code"], "BUDGET_EXHAUSTED")

    async def test_read_roles_cannot_write(self) -> None:
        async with running_app(self.server) as app:
            # The operator holds the tool, but only with an approval (item 8).
            for name, error in (
                ("monitoring-agent-staging", "PERMISSION_DENIED"),
                ("operator-console", "APPROVAL_REQUIRED"),
            ):
                code, output = await self.call(
                    app, name, "rerun_failed_jobs", run_id=50, reason="x" * 5
                )
                with self.subTest(name):
                    self.assertEqual(code, 1)
                    self.assertEqual(output["error"]["code"], error)
            code, output = await self.call(
                app, "monitoring-agent-staging", "analyze_failure", run_id=50
            )
        self.assertEqual(code, 0)
        self.assertEqual(output["recommendation"], "rerun")
        self.assertEqual(self.github.writes, [])

    async def test_reason_is_required(self) -> None:
        async with running_app(self.server) as app:
            code, output = await self.call(
                app, "incident-agent-staging", "rerun_failed_jobs", run_id=50
            )
        self.assertEqual((code, output["error"]["code"]), (1, "INVALID_INPUT"))
        self.assertEqual(self.github.writes, [])


if __name__ == "__main__":
    unittest.main()
