"""Item 5: the agent runtime (settings, spending cap, model loop) and incident-agent-staging."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

import httpx2

from ops.agents.common import check_agent
from ops.agents.config import AgentSettings, load_agent_settings
from ops.agents.incident import NEEDED_TOOLS, decide, handle, render
from ops.agents.model import parse_turn
from ops.agents.spend import KNOWN_PRICES, BudgetExceeded, Prices, SpendLedger
from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.policy import Policy
from ops.common.settings import ConfigError
from ops.servers.cicd.server import build_server
from ops.tests.support import (
    POLICY_FILE,
    Clock,
    ScenarioGitHub,
    job_log,
    make_scenario_service,
    running_app,
    unittest_output,
    write_identities,
)

BACKEND = "Backend lint and unit tests"
TERRA = KNOWN_PRICES["gpt-6.1-terra"]


def private(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o600)
    return path


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.key = private(self.tmp / "agent.key", "lmops_" + "k" * 40)
        self.env = {
            "LM_OPS_AGENT_IDENTITY": "incident-agent-staging",
            "LM_OPS_AGENT_KEY_FILE": str(self.key),
        }

    def test_defaults_are_the_agreed_model_and_cap(self) -> None:
        settings = load_agent_settings(self.env, home=self.tmp)
        self.assertEqual(settings.model, "gpt-6.1-terra")
        self.assertEqual(settings.weekly_cap_usd, Decimal("3"))
        self.assertEqual(settings.cicd_url, "http://127.0.0.1:18101/mcp")
        self.assertFalse(settings.ai_enabled)  # no model key file: rules only

    def test_problems_are_listed_together(self) -> None:
        self.key.chmod(0o644)
        env = {
            **self.env,
            "LM_OPS_CICD_URL": "http://ops.example.com/mcp",
            "LM_OPS_WEEKLY_CAP_USD": "lots",
            "LM_OPS_MODEL": "some-new-model",
            "LM_OPS_OPENAI_KEY_FILE": str(private(self.tmp / "openai.key", "sk-test")),
        }
        with self.assertRaises(ConfigError) as caught:
            load_agent_settings(env, home=self.tmp)
        message = str(caught.exception)
        for expected in (
            "chmod 600",
            "http only on this machine",
            "amount in USD",
            "No prices known",
        ):
            self.assertIn(expected, message)

    def test_the_deployment_agents_settings(self) -> None:
        settings = load_agent_settings(self.env, home=self.tmp)
        self.assertEqual(settings.containers_url, "http://127.0.0.1:18104/mcp")
        self.assertEqual(
            (settings.containers_timeout_s, settings.deploy_wait_s), (120, 420)
        )
        env = {
            **self.env,
            "LM_OPS_CONTAINERS_URL": "http://staging.example.com/mcp",
            "LM_OPS_DEPLOY_WAIT_S": "5",
        }
        with self.assertRaises(ConfigError) as caught:
            load_agent_settings(env, home=self.tmp)
        self.assertIn("LM_OPS_CONTAINERS_URL may use http only", str(caught.exception))
        self.assertIn(
            "LM_OPS_DEPLOY_WAIT_S must be a whole number from 30", str(caught.exception)
        )

    def test_the_monitoring_agents_settings(self) -> None:
        settings = load_agent_settings(self.env, home=self.tmp)
        self.assertEqual(settings.monitoring_url, "http://127.0.0.1:18103/mcp")
        self.assertEqual((settings.digest_hour, settings.remind_after_h), (8, 4))
        tuned = load_agent_settings(
            {
                **self.env,
                "LM_OPS_MONITOR_DIGEST_HOUR": "0",
                "LM_OPS_MONITOR_REMIND_AFTER_H": "2",
                "LM_OPS_MONITORING_TIMEOUT_S": "30",
            },
            home=self.tmp,
        )
        self.assertEqual(
            (tuned.digest_hour, tuned.remind_after_h, tuned.monitoring_timeout_s),
            (0, 2, 30),
        )
        env = {
            **self.env,
            "LM_OPS_MONITORING_URL": "http://monitor.example.com/mcp",
            "LM_OPS_MONITOR_DIGEST_HOUR": "24",
            "LM_OPS_MONITOR_REMIND_AFTER_H": "0",
        }
        with self.assertRaises(ConfigError) as caught:
            load_agent_settings(env, home=self.tmp)
        message = str(caught.exception)
        self.assertIn("LM_OPS_MONITORING_URL may use http only", message)
        self.assertIn(
            "LM_OPS_MONITOR_DIGEST_HOUR must be a whole number from 0", message
        )
        self.assertIn(
            "LM_OPS_MONITOR_REMIND_AFTER_H must be a whole number from 1", message
        )

    def test_unknown_model_works_with_explicit_prices(self) -> None:
        env = {
            **self.env,
            "LM_OPS_MODEL": "some-new-model",
            "LM_OPS_MODEL_PRICES": "0.5,0.05,2",
            "LM_OPS_OPENAI_KEY_FILE": str(private(self.tmp / "openai.key", "sk-test")),
        }
        settings = load_agent_settings(env, home=self.tmp)
        self.assertEqual(
            settings.prices, Prices(Decimal("0.5"), Decimal("0.05"), Decimal("2"))
        )


class SpendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.ledger = SpendLedger(
            Path(tempfile.mkdtemp()) / "spend.jsonl", Decimal("3"), self.clock
        )

    def test_cost_is_exact(self) -> None:
        # 8,000 fresh input + 2,000 cached + 1,000 output tokens on gpt-6.1-terra.
        self.assertEqual(TERRA.cost(10_000, 2_000, 1_000), Decimal("0.0131"))

    def test_reservations_count_until_settled(self) -> None:
        first = self.ledger.reserve(Decimal("1.00"), agent="a")
        self.assertEqual(self.ledger.spent(), Decimal("1.00"))
        self.ledger.settle(first, Decimal("0.02"))
        self.assertEqual(self.ledger.spent(), Decimal("0.02"))

    def test_the_cap_refuses_the_call_that_could_exceed_it(self) -> None:
        self.ledger.settle(self.ledger.reserve(Decimal("2.90")), Decimal("2.90"))
        with self.assertRaises(BudgetExceeded):
            self.ledger.reserve(Decimal("0.20"))
        self.ledger.reserve(Decimal("0.10"))  # still fits

    def test_spending_older_than_a_week_no_longer_counts(self) -> None:
        self.ledger.settle(self.ledger.reserve(Decimal("2.95")), Decimal("2.95"))
        self.clock.now += 7 * 24 * 3600 + 1
        self.assertEqual(self.ledger.spent(), Decimal(0))
        self.ledger.reserve(Decimal("2.95"))

    def test_ledger_files_are_private(self) -> None:
        self.ledger.reserve(Decimal("0.01"))
        self.assertEqual(self.ledger.path.stat().st_mode & 0o777, 0o600)


class ParseTests(unittest.TestCase):
    def test_function_calls_text_refusals_and_usage(self) -> None:
        turn = parse_turn(
            {
                "id": "resp_1",
                "status": "completed",
                "output": [
                    {"type": "reasoning", "id": "rs_1", "summary": []},
                    {
                        "type": "function_call",
                        "call_id": "c1",
                        "name": "get_run_logs",
                        "arguments": '{"run_id": 1}',
                    },
                    {
                        "type": "message",
                        "content": [{"type": "refusal", "refusal": "no"}],
                    },
                ],
                "usage": {
                    "input_tokens": 900,
                    "input_tokens_details": {"cached_tokens": 100},
                    "output_tokens": 50,
                    "output_tokens_details": {"reasoning_tokens": 30},
                },
            }
        )
        self.assertEqual(
            [(c.name, c.arguments) for c in turn.function_calls],
            [("get_run_logs", '{"run_id": 1}')],
        )
        self.assertEqual(turn.refusal, "no")
        self.assertEqual(
            (
                turn.usage.input_tokens,
                turn.usage.cached_tokens,
                turn.usage.output_tokens,
            ),
            (900, 100, 50),
        )


def model_turn(
    rid: str,
    *,
    call: tuple[str, dict] | None = None,
    text: str = "",
    tokens=(2000, 0, 300),
) -> dict:
    output: list[dict] = [{"type": "reasoning", "id": f"rs_{rid}", "summary": []}]
    if call:
        output.append(
            {
                "type": "function_call",
                "id": f"fc_{rid}",
                "call_id": f"call_{rid}",
                "name": call[0],
                "arguments": json.dumps(call[1]),
                "status": "completed",
            }
        )
    if text:
        output.append(
            {"type": "message", "content": [{"type": "output_text", "text": text}]}
        )
    return {
        "id": rid,
        "status": "completed",
        "output": output,
        "usage": {
            "input_tokens": tokens[0],
            "input_tokens_details": {"cached_tokens": tokens[1]},
            "output_tokens": tokens[2],
        },
    }


class FakeModel:
    """The Responses API, answering from a script; remembers each request."""

    def __init__(self, *turns: dict) -> None:
        self.turns = list(turns)
        self.requests: list[dict] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses"
        assert request.headers["authorization"] == "Bearer sk-test"
        self.requests.append(json.loads(request.content))
        return httpx2.Response(200, json=self.turns.pop(0))


def diagnosis(job: str, *, transient: bool) -> dict:
    return {
        "jobs": [
            {
                "job": job,
                "likely_cause": "The OpenAPI schema check found drift."
                if not transient
                else "A network timeout.",
                "closest_category": "unknown" if not transient else "infrastructure",
                "rerun_could_help": transient,
                "confidence": "medium",
                "evidence": ["Schema drift: /api/v1/loans"],
            }
        ],
        "summary": "The schema check failed; a developer must update the schema."
        if not transient
        else "Looks transient.",
    }


class IncidentAgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        keys = write_identities(self.tmp, ["incident-agent-staging"])
        key_file = private(self.tmp / "incident.key", keys["incident-agent-staging"])
        openai_key = private(self.tmp / "openai.key", "sk-test")
        self.settings = AgentSettings(
            identity="incident-agent-staging",
            key_file=key_file,
            cicd_url="http://127.0.0.1:18101/mcp",
            model="gpt-6.1-terra",
            reasoning_effort="low",
            openai_key_file=openai_key,
            openai_url="https://api.openai.com/v1",
            prices=TERRA,
            weekly_cap_usd=Decimal("3"),
            run_cap_usd=Decimal("0.50"),
            ledger_file=self.tmp / "spend.jsonl",
            max_steps=8,
            max_output_tokens=4000,
        )
        self.ledger = SpendLedger(self.settings.ledger_file, Decimal("3"))
        self.github = ScenarioGitHub()
        self.clock = Clock()
        self.service = make_scenario_service(self.github, self.clock)
        self.audit = AuditLog(self.tmp / "audit", "cicd")
        policy = Policy.from_file(POLICY_FILE)
        self.server = build_server(
            self.service,
            verifier=KeyVerifier(load_identities(self.tmp / "identities.json")),
            audit=self.audit,
            policy=lambda: policy,
        )

    async def asyncTearDown(self) -> None:
        await self.service.github.aclose()

    async def run_agent(self, model: FakeModel | None = None, **kwargs):
        async with running_app(self.server) as app:
            return await handle(
                self.settings,
                ledger=self.ledger,
                transport=httpx2.ASGITransport(app=app),
                model_transport=httpx2.MockTransport(model or FakeModel()),
                **{"run_id": None, "branch": None, **kwargs},
            )

    def add_unknown_failure(self, run_id: int) -> None:
        self.github.add_run(run_id, branch="test/ci-unknown", sha="7" * 40)
        log = job_log(
            "python scripts/check_openapi.py",
            ["Schema drift: /api/v1/loans response changed"],
        )
        self.github.add_job(run_id, 1, BACKEND, step="OpenAPI check", log=log)

    def writes(self) -> list[str]:
        return [path for _, path, _ in self.github.writes]

    async def test_lint_failure_is_escalated_by_the_rules_alone(self) -> None:
        self.github.add_run(60, branch="test/ci-lint", number=21)
        lint = job_log(
            "ruff check app",
            ["##[error]app/main.py:1:8: F401 `os` imported but unused"],
        )
        self.github.add_job(60, 1, BACKEND, step="Lint (ruff check)", log=lint)
        model = FakeModel()
        report = await self.run_agent(model, branch="test/ci-lint")
        self.assertEqual(
            (report.run_id, report.decision, report.error), (60, "escalate", None)
        )
        self.assertEqual(model.requests, [])  # no model call needed
        self.assertTrue(report.action["result"]["created"])
        text = render(report)
        self.assertIn("Decision: escalate", text)
        self.assertIn("Model: not used (the rules recognised every failure)", text)
        self.assertIn("issues/100", text)
        audited = {
            json.loads(line).get("correlation_id")
            for line in self.audit.path.read_text().splitlines()
        }
        self.assertIn(report.correlation_id, audited)

    async def test_flaky_test_is_rerun_then_left_alone_when_green(self) -> None:
        self.github.add_run(61, branch="test/ci-flaky")
        failing = job_log(
            "python -m unittest discover -s tests/unit -v",
            unittest_output(("test_flaky", "tests.unit.test_ci_probe.FlakyTests")),
        )
        self.github.add_job(61, 1, BACKEND, log=failing)
        first = await self.run_agent(run_id=61)
        self.assertEqual((first.decision, first.action["ok"]), ("rerun", True))
        audited = [
            json.loads(line) for line in self.audit.path.read_text().splitlines()
        ]
        reason = next(a for a in audited if a.get("target") == "rerun_failed_jobs")[
            "arguments"
        ]["reason"]
        self.assertEqual(
            reason, f"incident agent (rules): {BACKEND}: unit test, 3 rerun(s) left"
        )
        self.github.add_job(61, 2, BACKEND, conclusion="success")
        self.github.finish_attempt(61, "success")
        second = await self.run_agent(run_id=61)
        self.assertEqual((second.decision, second.action), ("none", None))
        self.assertEqual(self.writes(), ["actions/runs/61/rerun-failed-jobs"])

    async def test_model_diagnoses_unknown_failure_and_its_note_reaches_the_issue(
        self,
    ) -> None:
        self.add_unknown_failure(62)
        model = FakeModel(
            model_turn("r1", call=("get_run_logs", {"run_id": 62, "job": BACKEND})),
            model_turn(
                "r2",
                call=("report_diagnosis", diagnosis(BACKEND, transient=False)),
                tokens=(5000, 2000, 400),
            ),
        )
        report = await self.run_agent(model, run_id=62)
        self.assertEqual(report.decision, "escalate")
        self.assertIn("won't fix", report.why)
        self.assertEqual(report.model["stopped"], "answered")
        self.assertEqual(report.model["tool_calls"], ["get_run_logs"])
        # Only read-only tools were offered, although this identity holds write tools.
        offered = {tool["name"] for tool in model.requests[0]["tools"]}
        self.assertEqual(
            offered, {"get_run_logs", "get_pipeline_status", "report_diagnosis"}
        )
        self.assertTrue(model.requests[0]["tools"][-1]["strict"])
        self.assertEqual(model.requests[1]["previous_response_id"], "r1")
        self.assertEqual(model.requests[1]["input"][0]["type"], "function_call_output")
        self.assertIn("Schema drift", model.requests[1]["input"][0]["output"])
        body = self.github.issues[0]["body"]
        self.assertIn("AI-generated, not verified", body)
        self.assertIn("schema check failed", body)
        # Spending was recorded: two calls, settled at their actual cost.
        expected = TERRA.cost(2000, 0, 300) + TERRA.cost(5000, 2000, 400)
        self.assertEqual(self.ledger.spent(), expected)
        self.assertEqual(Decimal(report.model["cost_usd"]), expected)

    async def test_model_cannot_reach_write_tools(self) -> None:
        self.add_unknown_failure(63)
        model = FakeModel(
            model_turn(
                "r1", call=("rerun_failed_jobs", {"run_id": 63, "reason": "just do it"})
            ),
            model_turn(
                "r2", call=("report_diagnosis", diagnosis(BACKEND, transient=False))
            ),
        )
        report = await self.run_agent(model, run_id=63, dry_run=True)
        self.assertIn(
            "No tool named rerun_failed_jobs", model.requests[1]["input"][0]["output"]
        )
        self.assertEqual(self.github.writes, [])
        self.assertEqual(report.decision, "escalate")

    async def test_transient_diagnosis_allows_the_one_rerun(self) -> None:
        self.add_unknown_failure(64)
        model = FakeModel(
            model_turn(
                "r1", call=("report_diagnosis", diagnosis(BACKEND, transient=True))
            )
        )
        report = await self.run_agent(model, run_id=64)
        self.assertEqual(report.decision, "rerun")
        self.assertEqual(self.writes(), ["actions/runs/64/rerun-failed-jobs"])

    async def test_without_ai_the_rules_allow_one_rerun_of_an_unknown_failure(
        self,
    ) -> None:
        self.add_unknown_failure(65)
        report = await self.run_agent(run_id=65, use_ai=False)
        self.assertEqual(report.decision, "rerun")
        self.assertIn("AI is off", render(report))

    async def test_spent_budget_means_no_model_call_and_the_rules_decide(self) -> None:
        self.add_unknown_failure(66)
        self.ledger.settle(self.ledger.reserve(Decimal("2.999")), Decimal("2.999"))
        model = FakeModel()
        report = await self.run_agent(model, run_id=66, dry_run=True)
        self.assertEqual(model.requests, [])
        self.assertEqual(report.model["stopped"], "budget")
        self.assertIn("weekly model budget", report.model["detail"])
        self.assertEqual(report.decision, "rerun")

    async def test_a_model_that_never_answers_is_nudged_once_then_ignored(self) -> None:
        self.add_unknown_failure(67)
        model = FakeModel(
            model_turn("r1", text="Thinking..."),
            model_turn("r2", text="Still thinking."),
        )
        report = await self.run_agent(model, run_id=67, dry_run=True)
        self.assertEqual(report.model["stopped"], "no_answer")
        self.assertIn("report_diagnosis", model.requests[1]["input"][0]["content"])
        self.assertEqual(report.decision, "rerun")  # rules decide without a diagnosis

    async def test_report_keeps_terminal_control_characters_out(self) -> None:
        self.github.add_run(69, branch="test/ci-lint")
        hostile = job_log(
            "ruff check app", ["##[error]x.py:1:1: F401 \x1b]52;c;ZXZpbA==\x07"]
        )
        self.github.add_job(69, 1, BACKEND, step="Lint (ruff check)", log=hostile)
        report = await self.run_agent(run_id=69, dry_run=True)
        self.assertNotIn("\x1b", render(report))
        self.assertNotIn("\x07", render(report))

    async def test_dry_run_changes_nothing(self) -> None:
        self.github.add_run(68, branch="test/ci-lint")
        self.github.add_job(
            68,
            1,
            BACKEND,
            step="Lint (ruff check)",
            log=job_log("ruff check app", ["##[error]x.py:1:1: F401"]),
        )
        report = await self.run_agent(run_id=68, dry_run=True)
        self.assertEqual(self.github.writes, [])
        self.assertIn("Decision: would escalate", render(report))

    async def test_check_lists_tools_and_budget(self) -> None:
        # The CI half of --check; the staging servers' half is item 13b's
        # (test_incident_agent).
        out = io.StringIO()
        async with running_app(self.server) as app:
            with redirect_stdout(out):
                code = await check_agent(
                    self.settings,
                    url=self.settings.cicd_url,
                    needed=NEEDED_TOOLS,
                    call_model=False,
                    transport=httpx2.ASGITransport(app=app),
                )
        self.assertEqual(code, 0)
        self.assertIn("rerun_failed_jobs", out.getvalue())
        self.assertIn("$0.0000 of $3.0000", out.getvalue())


class DecisionTests(unittest.TestCase):
    def analysis(self, recommendation: str, *categories: str) -> dict:
        jobs = [
            {"name": f"job{i}", "category": c, "category_title": c, "reruns_left": 1}
            for i, c in enumerate(categories)
        ]
        return {"recommendation": recommendation, "summary": "s", "jobs": jobs}

    def test_the_model_can_only_make_the_agent_more_careful(self) -> None:
        self.assertEqual(
            decide(
                self.analysis("escalate", "unknown"), diagnosis("job0", transient=True)
            )[0],
            "escalate",
        )
        self.assertEqual(
            decide(
                self.analysis("rerun", "unknown"), diagnosis("job0", transient=False)
            )[0],
            "escalate",
        )
        self.assertEqual(
            decide(
                self.analysis("rerun", "unknown"), diagnosis("other", transient=True)
            )[0],
            "escalate",
        )
        self.assertEqual(
            decide(
                self.analysis("rerun", "unknown"), diagnosis("job0", transient=True)
            )[0],
            "rerun",
        )
        self.assertEqual(decide(self.analysis("rerun", "unit_test"), None)[0], "rerun")


if __name__ == "__main__":
    unittest.main()
