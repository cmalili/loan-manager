"""The server over HTTP, as the console reaches it: keys, audit lines, host checks."""

import json
import tempfile
import unittest
from pathlib import Path

from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from ops.common import keys
from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.policy import Policy
from ops.servers.cicd.server import build_server
from ops.tests.support import (
    POLICY_FILE,
    FakeGitHub,
    http_client,
    make_service,
    running_app,
    write_identities,
)

URL = "http://127.0.0.1:18101/mcp"


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.key = write_identities(tmp, ["operator-console"])["operator-console"]
        identities_file = tmp / "identities.json"
        self.audit = AuditLog(tmp / "audit", "cicd")
        verifier = KeyVerifier(
            load_identities(identities_file),
            on_rejected=lambda reason, name: self.audit.write(
                {"event": "authentication_rejected", "reason": reason}
            ),
        )
        self.service = make_service(FakeGitHub())
        self.server = build_server(
            self.service,
            verifier=verifier,
            audit=self.audit,
            policy=lambda: Policy.from_file(POLICY_FILE),
        )

    async def asyncTearDown(self) -> None:
        self.audit.close()
        await self.service.github.aclose()

    def audit_lines(self) -> list[dict]:
        return [json.loads(line) for line in self.audit.path.read_text().splitlines()]

    async def test_requests_without_a_known_key_are_refused(self) -> None:
        async with running_app(self.server) as app:
            async with http_client(app) as http:
                self.assertEqual((await http.post("/mcp", json={})).status_code, 401)
            async with http_client(
                app, {"Authorization": f"Bearer {keys.new_key()}"}
            ) as http:
                self.assertEqual((await http.post("/mcp", json={})).status_code, 401)
        lines = self.audit_lines()
        self.assertEqual([line["event"] for line in lines], ["authentication_rejected"])

    async def test_known_key_can_call_tools_and_each_call_is_audited(self) -> None:
        headers = {
            "Authorization": f"Bearer {self.key}",
            "X-Correlation-ID": "console-test-0001",
        }
        async with running_app(self.server) as app, http_client(app, headers) as http:
            async with Client(streamable_http_client(URL, http_client=http)) as client:
                ok = await client.call_tool("get_pipeline_status", {"pr": 2})
                bad = await client.call_tool("get_pipeline_status", {"limit": 0})
        self.assertFalse(ok.is_error)
        self.assertTrue(bad.is_error)
        self.assertEqual(
            json.loads(bad.content[0].text)["error"]["correlation_id"],
            "console-test-0001",
        )
        calls = [
            line for line in self.audit_lines() if line.get("method") == "tools/call"
        ]
        self.assertEqual(
            [
                (c["identity"], c["target"], c["outcome"], c["error_code"])
                for c in calls
            ],
            [
                ("operator-console", "get_pipeline_status", "ok", None),
                ("operator-console", "get_pipeline_status", "error", "INVALID_INPUT"),
            ],
        )
        self.assertEqual(calls[0]["arguments"], {"pr": 2})
        self.assertEqual(calls[0]["correlation_id"], "console-test-0001")
        self.assertEqual(self.audit.path.stat().st_mode & 0o777, 0o600)

    async def test_requests_for_another_host_are_refused(self) -> None:
        # DNS rebinding protection: a web page can't reach the server through a name it controls.
        headers = {"Authorization": f"Bearer {self.key}", "Host": "attacker.example"}
        async with running_app(self.server) as app, http_client(app, headers) as http:
            response = await http.post("/mcp", json={})
        self.assertGreaterEqual(response.status_code, 400)
        self.assertNotEqual(response.status_code, 401)

    async def test_health_check_needs_no_key_and_reveals_nothing(self) -> None:
        async with running_app(self.server) as app, http_client(app) as http:
            response = await http.get("/healthz")
        self.assertEqual(response.status_code, 200)
        answer = response.json()
        github = answer.pop("github")  # how many requests are left, only numbers
        self.assertEqual(set(github), {"limit", "remaining", "paused_s"})
        self.assertTrue(all(v is None or isinstance(v, int) for v in github.values()))
        self.assertEqual(set(answer), {"status", "server", "version"})


if __name__ == "__main__":
    unittest.main()
