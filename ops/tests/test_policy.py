import unittest

from ops.common.policy import Policy
from ops.tests.support import POLICY_FILE

BASE = """
version: 1
identities:
  operator-console: operator
  incident-agent-staging: incident
roles:
  ci-reader:
    grants:
      cicd:
        tools: [get_pipeline_status]
        resources: ["cicd://docs/*"]
  incident:
    inherits: [ci-reader]
    grants:
      cicd:
        tools:
          - get_run_logs
          - {name: rerun_failed_jobs, when: [freeze_off]}
  operator:
    inherits: [ci-reader]
    grants:
      cicd:
        tools: ["@read"]
        prompts: [triage-pipeline-failure]
"""


def facts(**values: bool) -> dict:
    async def constant(value: bool) -> bool:
        return value

    return {
        name: (lambda value=value: constant(value)) for name, value in values.items()
    }


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.policy = Policy.from_text(BASE)

    async def allowed(
        self, identity: str, kind: str, name: str, **kwargs: object
    ) -> bool:
        return (
            await self.policy.decide(identity, "cicd", kind, name, **kwargs)
        ).allowed

    async def test_grants_are_inherited_and_everything_else_is_denied(self) -> None:
        self.assertTrue(
            await self.allowed("incident-agent-staging", "tools", "get_pipeline_status")
        )
        self.assertTrue(
            await self.allowed("incident-agent-staging", "tools", "get_run_logs")
        )
        self.assertFalse(
            await self.allowed("incident-agent-staging", "tools", "list_artifacts")
        )
        self.assertFalse(
            await self.allowed(
                "incident-agent-staging", "prompts", "triage-pipeline-failure"
            )
        )
        self.assertFalse(
            await self.allowed("nobody-at-all", "tools", "get_pipeline_status")
        )
        decision = await self.policy.decide(
            "incident-agent-staging", "git", "tools", "get_pr_diff"
        )
        self.assertEqual(
            decision.reason, "role incident has no grant for tool get_pr_diff on git"
        )

    async def test_read_tag_covers_read_only_tools_only(self) -> None:
        self.assertTrue(
            await self.allowed(
                "operator-console", "tools", "list_artifacts", read_only=True
            )
        )
        self.assertFalse(
            await self.allowed(
                "operator-console", "tools", "cancel_pipeline", read_only=False
            )
        )

    async def test_resources_match_by_pattern(self) -> None:
        self.assertTrue(
            await self.allowed(
                "incident-agent-staging", "resources", "cicd://docs/migration-policy"
            )
        )
        self.assertFalse(
            await self.allowed(
                "incident-agent-staging", "resources", "cicd://workflows"
            )
        )

    async def test_conditions_fail_closed(self) -> None:
        tool = "rerun_failed_jobs"
        self.assertTrue(
            await self.allowed(
                "incident-agent-staging", "tools", tool, facts=facts(freeze_off=True)
            )
        )
        refused = await self.policy.decide(
            "incident-agent-staging",
            "cicd",
            "tools",
            tool,
            facts=facts(freeze_off=False),
        )
        self.assertEqual(refused.reason, "condition not met: freeze_off")
        self.assertFalse(
            await self.allowed("incident-agent-staging", "tools", tool)
        )  # no provider

        async def broken() -> bool:
            raise RuntimeError("can't tell")

        self.assertFalse(
            await self.allowed(
                "incident-agent-staging", "tools", tool, facts={"freeze_off": broken}
            )
        )
        # Listed (the grant exists); the condition is checked at call time.
        self.assertTrue(
            self.policy.visible("incident-agent-staging", "cicd", "tools", tool)
        )

    def test_version_is_a_hash_of_the_text(self) -> None:
        self.assertEqual(len(self.policy.version), 12)
        self.assertNotEqual(
            Policy.from_text(BASE + "\n# changed\n").version, self.policy.version
        )

    def test_bad_files_are_rejected_with_a_reason(self) -> None:
        cases = {
            "version: 1": BASE.replace("version: 1", "version: 2"),
            "unknown role 'admin'": BASE.replace(
                "operator-console: operator", "operator-console: admin"
            ),
            "unknown conditions": BASE.replace("freeze_off", "freez_off"),
            "inheritance cycle": BASE.replace(
                "  ci-reader:\n    grants:",
                "  ci-reader:\n    inherits: [incident]\n    grants:",
            ),
            "applies to tools only": BASE.replace(
                "prompts: [triage-pipeline-failure]", 'prompts: ["@read"]'
            ),
            "not valid YAML": "version: [1",
        }
        for message, text in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                Policy.from_text(text)


class RepositoryPolicyTests(unittest.IsolatedAsyncioTestCase):
    """ops/policy.yaml itself: the access matrix in docs/ops/design.md, section 5.2."""

    async def test_cicd_grants_per_identity(self) -> None:
        policy = Policy.from_file(POLICY_FILE)
        reads = {
            "get_pipeline_status",
            "get_run_logs",
            "list_artifacts",
            "analyze_failure",
            "assess_change_risk",
            "check_approval",
            "get_ci_metrics",
            "list_approvals",
        }
        writes = {
            "rerun_failed_jobs",
            "cancel_pipeline",
            "escalate_failure",
            "trigger_pipeline",
            "request_approval",
            "log_audit_event",
        }
        approval = {"trigger_pipeline", "rerun_failed_jobs", "cancel_pipeline"}
        expected = {
            # Its writes go through Christopher's approval (item 8).
            "operator-console": reads
            | approval
            | {"request_approval", "log_audit_event"},
            "monitoring-agent-staging": reads | {"log_audit_event"},
            "deployment-agent-staging": {
                "get_pipeline_status",
                "list_artifacts",
                "assess_change_risk",
                "check_approval",
                "trigger_pipeline",
                "request_approval",
                "log_audit_event",
            },
            "incident-agent-staging": {
                "get_pipeline_status",
                "get_run_logs",
                "analyze_failure",
                "rerun_failed_jobs",
                "cancel_pipeline",
                "escalate_failure",
                "log_audit_event",
            },
            "pr-review-agent": {
                "get_pipeline_status",
                "get_run_logs",
                "analyze_failure",
            },
            # Item 11b: CI statistics only; it changes nothing.
            "metrics-exporter": {"get_ci_metrics"},
        }
        for identity, tools in expected.items():
            decisions = {
                tool: await policy.decide(
                    identity, "cicd", "tools", tool, read_only=tool in reads
                )
                for tool in reads | writes
            }
            granted = {tool for tool, d in decisions.items() if d.allowed}
            gated = {tool for tool, d in decisions.items() if d.needs_approval}
            with self.subTest(identity):
                self.assertEqual(granted, tools)
                self.assertEqual(
                    gated, approval if identity == "operator-console" else set()
                )

    async def test_containers_grants_per_identity(self) -> None:
        """Item 10a: who may read staging, deploy and roll back."""
        policy = Policy.from_file(POLICY_FILE)
        reads = {
            "get_service_status",
            "get_service_logs",
            "check_health",
            "plan_deploy",
            "get_deployment_status",
        }
        writes = {"deploy_application", "rollback_application", "backup_database"}
        expected = {
            "operator-console": (
                reads | {"deploy_application", "rollback_application"},
                {"deploy_application", "rollback_application"},
            ),
            "monitoring-agent-staging": (reads, set()),
            "deployment-agent-staging": (
                reads - {"get_service_logs"} | writes,
                {"rollback_application"},
            ),
            "incident-agent-staging": (reads - {"plan_deploy"}, set()),
            "pr-review-agent": (set(), set()),
        }
        for identity, (tools, approval) in expected.items():
            decisions = {
                tool: await policy.decide(
                    identity, "containers", "tools", tool, read_only=tool in reads
                )
                for tool in reads | writes
            }
            granted = {tool for tool, d in decisions.items() if d.allowed}
            gated = {tool for tool, d in decisions.items() if d.needs_approval}
            with self.subTest(identity):
                self.assertEqual(granted, tools)
                self.assertEqual(gated, approval)

    async def test_monitoring_grants_per_identity(self) -> None:
        """Item 12a: only the monitor opens incidents; the incident agent resolves them."""
        policy = Policy.from_file(POLICY_FILE)
        reads = {
            "check_alert_status",
            "query_pipeline_metrics",
            "get_delivery_metrics",
            "get_incidents",
            "get_notifications",
            "get_security_alerts",
        }
        writes = {
            "send_alert",
            "create_incident",
            "update_incident",
            "resolve_incident",
        }
        expected = {
            # The console reads only: it builds on `observer`, not on the monitor.
            "operator-console": reads,
            "monitoring-agent-staging": reads
            | {"send_alert", "create_incident", "update_incident"},
            "incident-agent-staging": reads | {"update_incident", "resolve_incident"},
            # Item 13b: the incident a rollback is for, and its timeline.
            "deployment-agent-staging": {"get_incidents", "update_incident"},
            "pr-review-agent": set(),
            "event-poller": set(),
            "metrics-exporter": set(),
        }
        for identity, tools in expected.items():
            decisions = {
                tool: await policy.decide(
                    identity, "monitoring", "tools", tool, read_only=tool in reads
                )
                for tool in reads | writes
            }
            granted = {tool for tool, d in decisions.items() if d.allowed}
            with self.subTest(identity):
                self.assertEqual(granted, tools)
                self.assertFalse(any(d.needs_approval for d in decisions.values()))
        self.assertTrue(
            policy.visible(
                "monitoring-agent-staging",
                "monitoring",
                "resources",
                "monitoring://rules",
            )
        )
        self.assertFalse(
            policy.visible(
                "pr-review-agent", "monitoring", "resources", "monitoring://rules"
            )
        )

    async def test_read_grants_never_reach_write_tools(self) -> None:
        """`@read` covers analyze_failure, but no write tool, even with a read-looking name."""
        policy = Policy.from_file(POLICY_FILE)
        for tool in ("rerun_failed_jobs", "escalate_failure", "trigger_pipeline"):
            decision = await policy.decide(
                "monitoring-agent-staging", "cicd", "tools", tool, read_only=False
            )
            with self.subTest(tool):
                self.assertFalse(decision.allowed)


if __name__ == "__main__":
    unittest.main()
