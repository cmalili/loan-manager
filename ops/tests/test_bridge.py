"""The console bridge: stdio side in process, HTTP side against the real app."""

import json
import tempfile
import unittest
from pathlib import Path

import httpx2
from mcp import Client

from ops.common import keys
from ops.common.auth import KeyVerifier, load_identities
from ops.console.bridge import Upstream, build_bridge
from ops.servers.cicd.server import build_server
from ops.tests.support import FakeGitHub, make_service, running_app, write_identities

URL = "http://127.0.0.1:18101/mcp"


def refuse(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("connection refused", request=request)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.key = write_identities(tmp, ["operator-console"])["operator-console"]
        identities_file = tmp / "identities.json"
        self.tools_cache = tmp / "cache" / "lm-ops-cicd-tools.json"
        self.service = make_service(FakeGitHub())
        self.server = build_server(
            self.service, verifier=KeyVerifier(load_identities(identities_file))
        )

    async def asyncTearDown(self) -> None:
        await self.service.github.aclose()

    async def test_forwards_tools_resources_and_prompts(self) -> None:
        async with running_app(self.server) as app:
            upstream = Upstream(URL, self.key, transport=httpx2.ASGITransport(app=app))
            async with Client(
                build_bridge(upstream, "lm-ops-cicd", self.tools_cache)
            ) as client:
                tools = [tool.name for tool in (await client.list_tools()).tools]
                result = await client.call_tool("get_pipeline_status", {"pr": 2})
                checklist = await client.read_resource("cicd://docs/release-checklist")
                prompt = await client.get_prompt("triage-pipeline-failure", {})
        self.assertEqual(
            sorted(tools),
            [
                "analyze_failure",
                "assess_change_risk",
                "cancel_pipeline",
                "check_approval",
                "escalate_failure",
                "get_ci_metrics",
                "get_pipeline_status",
                "get_run_logs",
                "list_approvals",
                "list_artifacts",
                "list_workflow_runs",
                "log_audit_event",
                "request_approval",
                "rerun_failed_jobs",
                "trigger_pipeline",
            ],
        )
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["runs"][1]["conclusion"], "failure")
        self.assertIn("## Release Checklist", checklist.contents[0].text)
        self.assertIn("most recent failed run", prompt.messages[0].content.text)
        self.assertTrue(self.tools_cache.is_file())

    async def test_server_down_keeps_tools_listed_and_explains_failed_calls(
        self,
    ) -> None:
        async with running_app(self.server) as app:
            upstream = Upstream(URL, self.key, transport=httpx2.ASGITransport(app=app))
            async with Client(
                build_bridge(upstream, "lm-ops-cicd", self.tools_cache)
            ) as client:
                await client.list_tools()  # fills the cache
        down = Upstream(URL, self.key, transport=httpx2.MockTransport(refuse))
        async with Client(
            build_bridge(down, "lm-ops-cicd", self.tools_cache)
        ) as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool("get_pipeline_status", {})
        self.assertEqual(len(tools), 15)
        error = json.loads(result.content[0].text)["error"]
        self.assertTrue(result.is_error)
        self.assertEqual(error["code"], "CONSOLE_SERVER_DOWN")

    async def test_rejected_key_is_reported_clearly(self) -> None:
        async with running_app(self.server) as app:
            upstream = Upstream(
                URL, keys.new_key(), transport=httpx2.ASGITransport(app=app)
            )
            async with Client(
                build_bridge(upstream, "lm-ops-cicd", self.tools_cache)
            ) as client:
                result = await client.call_tool("get_pipeline_status", {})
        self.assertEqual(
            json.loads(result.content[0].text)["error"]["code"], "CONSOLE_KEY_REJECTED"
        )


if __name__ == "__main__":
    unittest.main()
