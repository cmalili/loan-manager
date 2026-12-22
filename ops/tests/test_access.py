"""Access control end to end: real policy file, real keys, HTTP, audit lines.

Calls go through ops.console.call, the command-line client, so it is tested too.
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import httpx2

from ops.common.audit import AuditLog, SecurityMonitor
from ops.common.auth import KeyVerifier, load_identities
from ops.common.policy import Policy
from ops.common.reloading import ReloadingFile
from ops.console.bridge import Upstream
from ops.console.call import run
from ops.servers.cicd.server import build_server
from ops.tests.support import (
    FAILED_RUN,
    MASTER_RUN,
    POLICY_FILE,
    FakeGitHub,
    make_service,
    running_app,
    write_identities,
)

URL = "http://127.0.0.1:18101/mcp"
NAMES = [
    "operator-console",
    "incident-agent-staging",
    "deployment-agent-staging",
    "unlisted-agent",
]


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.keys = write_identities(self.dir, NAMES)
        self.policy_path = self.dir / "policy.yaml"
        shutil.copy(POLICY_FILE, self.policy_path)
        self.policy_path.chmod(0o644)
        self.audit = AuditLog(self.dir / "audit", "cicd")
        self.policy = ReloadingFile(
            self.policy_path, Policy.from_file, label="policy", check_interval_s=0
        )
        identities = ReloadingFile(
            self.dir / "identities.json", load_identities, label="identities"
        )
        self.fake = FakeGitHub()
        self.service = make_service(self.fake)
        self.server = build_server(
            self.service,
            verifier=KeyVerifier(identities.get),
            audit=self.audit,
            policy=self.policy.get,
            monitor=SecurityMonitor(self.audit, threshold=3),
        )

    async def asyncTearDown(self) -> None:
        self.audit.close()
        await self.service.github.aclose()

    async def as_identity(
        self, app, name: str, command: str, tool: str | None = None, **arguments
    ):
        transport = httpx2.ASGITransport(app=app)
        return await run(
            URL, self.keys[name], command, tool, arguments, transport=transport
        )

    def audit_lines(self) -> list[dict]:
        return [json.loads(line) for line in self.audit.path.read_text().splitlines()]

    async def test_each_identity_sees_only_its_tools(self) -> None:
        async with running_app(self.server) as app:
            seen = {
                name: (await self.as_identity(app, name, "tools"))[1] for name in NAMES
            }
        self.assertEqual(
            sorted(seen["operator-console"]),
            [
                "analyze_failure",
                "assess_change_risk",
                "cancel_pipeline",  # with an approval (item 8)
                "check_approval",
                "get_ci_metrics",
                "get_pipeline_status",
                "get_run_logs",
                "list_approvals",  # item 12b
                "list_artifacts",
                "list_workflow_runs",
                "log_audit_event",
                "request_approval",
                "rerun_failed_jobs",  # with an approval
                "trigger_pipeline",  # with an approval
            ],
        )
        self.assertEqual(
            sorted(seen["incident-agent-staging"]),
            [
                "analyze_failure",
                "cancel_pipeline",
                "escalate_failure",
                "get_pipeline_status",
                "get_run_logs",
                "log_audit_event",
                "rerun_failed_jobs",
            ],
        )
        self.assertEqual(
            sorted(seen["deployment-agent-staging"]),
            [
                "assess_change_risk",
                "check_approval",
                "get_pipeline_status",
                "list_artifacts",
                "log_audit_event",
                "request_approval",
                "trigger_pipeline",
            ],
        )
        self.assertEqual(seen["unlisted-agent"], [])

    async def test_refused_call_never_runs_and_is_audited(self) -> None:
        async with running_app(self.server) as app:
            code, output = await self.as_identity(
                app,
                "incident-agent-staging",
                "call",
                "list_artifacts",
                run_id=MASTER_RUN,
            )
            ok_code, _ = await self.as_identity(
                app, "incident-agent-staging", "call", "get_run_logs", run_id=FAILED_RUN
            )
        self.assertEqual((code, ok_code), (1, 0))
        error = output["error"]
        self.assertEqual(error["code"], "PERMISSION_DENIED")
        self.assertIn(
            "incident-agent-staging (role incident) may not call list_artifacts on cicd",
            error["message"],
        )
        self.assertEqual(error["context"]["role"], "incident")
        self.assertFalse(error["retry_safe"])
        # The tool never ran: no request for the run's artifacts reached GitHub.
        self.assertFalse(any("artifacts" in str(r.url) for r in self.fake.requests))
        refused, allowed = [
            line for line in self.audit_lines() if line.get("method") == "tools/call"
        ]
        version = Policy.from_file(self.policy_path).version
        self.assertEqual(
            (
                refused["identity"],
                refused["role"],
                refused["target"],
                refused["outcome"],
                refused["error_code"],
                refused["policy_version"],
            ),
            (
                "incident-agent-staging",
                "incident",
                "list_artifacts",
                "refused",
                "PERMISSION_DENIED",
                version,
            ),
        )
        self.assertEqual((allowed["outcome"], allowed["source"]), ("ok", "127.0.0.1"))

    async def test_resources_and_prompts_follow_the_policy(self) -> None:
        async with running_app(self.server) as app:
            transport = httpx2.ASGITransport(app=app)
            async with Upstream(
                URL, self.keys["deployment-agent-staging"], transport=transport
            ).client() as client:
                prompts = [p.name for p in (await client.list_prompts()).prompts]
                resources = [
                    str(r.uri) for r in (await client.list_resources()).resources
                ]
                with self.assertRaises(Exception) as refused:
                    await client.get_prompt("triage-pipeline-failure", {})
        self.assertEqual(prompts, [])
        self.assertIn("cicd://docs/release-checklist", resources)
        self.assertIn("PERMISSION_DENIED", str(refused.exception))
        self.assertEqual(self.audit_lines()[-1]["outcome"], "refused")

    async def test_policy_change_applies_without_a_restart(self) -> None:
        text = self.policy_path.read_text()
        async with running_app(self.server) as app:
            before, _ = await self.as_identity(
                app,
                "incident-agent-staging",
                "call",
                "list_artifacts",
                run_id=MASTER_RUN,
            )
            anchor = "          - get_run_logs\n          - analyze_failure\n"
            self.assertIn(anchor, text)
            granted = text.replace(anchor, anchor + "          - list_artifacts\n")
            self.policy_path.write_text(granted)
            after, _ = await self.as_identity(
                app,
                "incident-agent-staging",
                "call",
                "list_artifacts",
                run_id=MASTER_RUN,
            )
            self.policy_path.write_text("version: [broken")
            still, _ = await self.as_identity(
                app,
                "incident-agent-staging",
                "call",
                "list_artifacts",
                run_id=MASTER_RUN,
            )
        self.assertEqual(
            (before, after, still), (1, 0, 0)
        )  # refused, then granted, broken edit ignored
        versions = [
            line["policy_version"]
            for line in self.audit_lines()
            if line.get("method") == "tools/call"
        ]
        self.assertNotEqual(versions[0], versions[1])
        self.assertEqual(versions[1], versions[2])

    async def test_a_burst_of_refusals_raises_a_security_alert(self) -> None:
        async with running_app(self.server) as app:
            for _ in range(3):
                await self.as_identity(
                    app, "unlisted-agent", "call", "get_pipeline_status"
                )
        alerts = [
            line for line in self.audit_lines() if line.get("event") == "security_alert"
        ]
        self.assertEqual(
            [(a["alert"], a["identity"]) for a in alerts],
            [("refused_burst", "unlisted-agent")],
        )


if __name__ == "__main__":
    unittest.main()
