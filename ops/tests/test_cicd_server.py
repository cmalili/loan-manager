"""The `cicd` server end to end through an in-process MCP client, on item 2's runs."""

import json
import unittest

import httpx2
from mcp import Client

from ops.servers.cicd.server import build_server
from ops.tests.support import (
    DIGESTS,
    FAILED_RUN,
    GREEN_PR_RUN,
    MASTER_RUN,
    MASTER_SHA,
    Clock,
    FakeGitHub,
    error_of,
    fixture,
    make_service,
)


class CicdServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.fake = FakeGitHub()
        self.clock = Clock()
        self.service = make_service(self.fake, self.clock)
        self.client = Client(build_server(self.service))
        await self.client.__aenter__()

    async def asyncTearDown(self) -> None:
        await self.client.__aexit__(None, None, None)
        await self.service.github.aclose()

    async def call(self, tool: str, **arguments: object) -> dict:
        result = await self.client.call_tool(tool, arguments)
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    async def test_discovery_lists_tools_resources_and_prompt(self) -> None:
        tools = {tool.name: tool for tool in (await self.client.list_tools()).tools}
        reads = {
            "get_pipeline_status",
            "get_run_logs",
            "list_artifacts",
            "analyze_failure",
            "list_workflow_runs",
            "assess_change_risk",
            "check_approval",
            "get_ci_metrics",
            "list_approvals",
        }
        writes = {
            "rerun_failed_jobs",
            "cancel_pipeline",
            "trigger_pipeline",
            "escalate_failure",
            "request_approval",
            "log_audit_event",
        }
        self.assertEqual(set(tools), reads | writes)
        for tool in tools.values():
            with self.subTest(tool.name):
                # @read grants rely on this hint, so a write tool must never claim it.
                self.assertEqual(tool.annotations.read_only_hint, tool.name in reads)
                self.assertTrue(tool.annotations.idempotent_hint)
                self.assertIsNotNone(tool.output_schema)
        self.assertTrue(tools["cancel_pipeline"].annotations.destructive_hint)
        for name in writes - {"escalate_failure", "log_audit_event"}:
            self.assertIn("reason", tools[name].input_schema["required"])
        limit = tools["get_pipeline_status"].input_schema["properties"]["limit"]
        self.assertEqual((limit["minimum"], limit["maximum"]), (1, 20))
        resources = {str(r.uri) for r in (await self.client.list_resources()).resources}
        self.assertEqual(
            resources,
            {
                "cicd://workflows",
                "cicd://docs/release-checklist",
                "cicd://docs/migration-policy",
            },
        )
        templates = [
            t.uri_template
            for t in (await self.client.list_resource_templates()).resource_templates
        ]
        self.assertEqual(templates, ["cicd://workflows/{file}"])
        prompts = [p.name for p in (await self.client.list_prompts()).prompts]
        self.assertEqual(prompts, ["triage-pipeline-failure"])

    async def test_status_of_a_pull_request_shows_the_red_then_green_runs(self) -> None:
        status = await self.call("get_pipeline_status", pr=2)
        self.assertEqual(
            [(r["number"], r["conclusion"]) for r in status["runs"]],
            [(2, "success"), (1, "failure")],
        )
        self.assertTrue(status["target"]["merged"])
        failed_run = status["runs"][1]
        failed_jobs = {
            job["name"]: job["failed_steps"]
            for job in failed_run["jobs"]
            if job["conclusion"] == "failure"
        }
        self.assertEqual(
            failed_jobs["Backend lint and unit tests"],
            ["Lint (ruff check)", "Format check (ruff format)"],
        )
        self.assertIn("PR #2 (merged)", status["summary"])
        self.assertIn(f"get_run_logs(run_id={FAILED_RUN})", " ".join(status["hints"]))
        self.assertEqual(status["freshness"]["source"], "live")

    async def test_default_branch_status_points_to_published_images(self) -> None:
        status = await self.call("get_pipeline_status", include_jobs=False)
        self.assertEqual(
            status["target"],
            {
                "kind": "branch",
                "value": "master",
                "head_sha": MASTER_SHA,
                "pr_state": None,
                "merged": None,
                "merge_commit_sha": None,
            },
        )
        self.assertIsNone(status["runs"][0]["jobs"])
        self.assertIn(f"list_artifacts(run_id={MASTER_RUN})", status["hints"][0])

    async def test_run_logs_summarize_each_failed_job(self) -> None:
        logs = await self.call("get_run_logs", run_id=FAILED_RUN)
        jobs = {job["name"]: job for job in logs["jobs"]}
        self.assertEqual(len(jobs), 3)
        backend = jobs["Backend lint and unit tests"]
        self.assertEqual(
            [s["step"] for s in backend["steps"]],
            ["Lint (ruff check)", "Format check (ruff format)"],
        )
        self.assertIn("untrusted", logs["data_notice"])
        # The signed log URL is fetched without the GitHub token.
        log_requests = [r for r in self.fake.requests if r.url.host == "logs.example"]
        self.assertEqual(len(log_requests), 3)
        self.assertTrue(all("authorization" not in r.headers for r in log_requests))

    async def test_artifacts_of_the_master_run_include_image_digests(self) -> None:
        artifacts = await self.call("list_artifacts", run_id=MASTER_RUN)
        images = {image["image"]: image for image in artifacts["images"]}
        backend = images["ghcr.io/cmalili/loan-manager-backend"]
        self.assertTrue(backend["published"])
        self.assertEqual(backend["digest"], DIGESTS["loan-manager-backend"])
        self.assertEqual(
            backend["pull_command"],
            f"docker pull ghcr.io/cmalili/loan-manager-backend:{MASTER_SHA}",
        )
        self.assertEqual(len(artifacts["actions_artifacts"]), 2)

    async def test_pull_request_commit_has_no_images(self) -> None:
        pr_head = fixture(f"run_{GREEN_PR_RUN}.json")["head_sha"]
        artifacts = await self.call("list_artifacts", commit=pr_head)
        self.assertIsNone(artifacts["run"])
        self.assertEqual(len(artifacts["actions_artifacts"]), 2)
        self.assertTrue(
            all(image["published"] is False for image in artifacts["images"])
        )

    async def test_registry_outage_marks_only_the_images_unknown(self) -> None:
        def registry_down(request):
            raise httpx2.ConnectError("refused", request=request)

        self.service.registry._http = httpx2.AsyncClient(
            transport=httpx2.MockTransport(registry_down)
        )
        artifacts = await self.call("list_artifacts", run_id=MASTER_RUN)
        self.assertEqual(len(artifacts["actions_artifacts"]), 2)
        self.assertTrue(
            all(image["published"] is None for image in artifacts["images"])
        )
        self.assertIn("UPSTREAM_UNAVAILABLE", artifacts["images"][0]["error"])

    async def test_invalid_arguments_get_a_structured_error(self) -> None:
        cases = [
            ({"limit": 50}, "limit"),
            ({"branch": "../etc"}, "branch"),
            ({"commit": "not-a-sha"}, "commit"),
        ]
        for arguments, field in cases:
            with self.subTest(arguments):
                error = error_of(
                    await self.client.call_tool("get_pipeline_status", arguments)
                )
                self.assertEqual(error["code"], "INVALID_INPUT")
                self.assertEqual(error["context"]["problems"][0]["field"], field)
                self.assertFalse(error["retry_safe"])
        error = error_of(
            await self.client.call_tool(
                "get_pipeline_status", {"branch": "master", "pr": 2}
            )
        )
        self.assertEqual(
            (error["code"], error["context"]["given"]),
            ("INVALID_INPUT", ["branch", "pr"]),
        )

    async def test_unknown_run_is_not_found(self) -> None:
        error = error_of(await self.client.call_tool("get_run_logs", {"run_id": 123}))
        self.assertEqual(error["code"], "NOT_FOUND")
        self.assertIn("remediation", error)

    async def test_outage_serves_stale_data_then_reports_unavailable(self) -> None:
        await self.call("get_pipeline_status", pr=2)
        self.clock.now += 120  # past the time-to-live
        self.fake.down = True
        stale = await self.call("get_pipeline_status", pr=2)
        self.assertEqual(stale["freshness"]["source"], "stale")
        self.assertIn("UPSTREAM_UNAVAILABLE", stale["freshness"]["note"])
        self.assertEqual(len(stale["runs"]), 2)
        # Nothing cached for this question, so there is no safe answer to give.
        error = error_of(
            await self.client.call_tool("get_pipeline_status", {"branch": "feature/x"})
        )
        self.assertEqual(error["code"], "UPSTREAM_UNAVAILABLE")
        self.assertTrue(error["retry_safe"])
        self.assertEqual(error["context"]["github_status"]["indicator"], "major")

    async def test_resources_and_prompt(self) -> None:
        checklist = (
            (await self.client.read_resource("cicd://docs/release-checklist"))
            .contents[0]
            .text
        )
        self.assertTrue(
            checklist.startswith("> Source: docs/deployment.md on master (live")
        )
        self.assertIn("## Release Checklist", checklist)
        self.assertNotIn("## Migration Policy", checklist)
        workflows = json.loads(
            (await self.client.read_resource("cicd://workflows")).contents[0].text
        )
        self.assertEqual(workflows[0]["definition"], "cicd://workflows/ci.yml")
        definition = (
            (await self.client.read_resource("cicd://workflows/ci.yml"))
            .contents[0]
            .text
        )
        self.assertIn("name: CI", definition)
        prompt = await self.client.get_prompt(
            "triage-pipeline-failure", {"run_id": str(FAILED_RUN)}
        )
        text = prompt.messages[0].content.text
        self.assertIn(f"Run {FAILED_RUN}.", text)
        self.assertIn("| Dependency |", text)


if __name__ == "__main__":
    unittest.main()
