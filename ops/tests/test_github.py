"""GitHub App installation tokens: one per scope, so reads never carry write permissions."""

import json
import unittest
from datetime import datetime, timezone

import httpx2
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ops.common.errors import ErrorCode, OpsError
from ops.common.github import AppInstallationAuth, GitHubClient
from ops.servers.cicd.config import CICD_PERMISSIONS
from ops.tests.support import Clock

REPO = "cmalili/loan-manager"


def private_key() -> tuple[str, object]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


class FakeApp:
    """api.github.com as a GitHub App sees it."""

    def __init__(self, public_key: object, grant_write: bool = True) -> None:
        self.public_key = public_key
        self.grant_write = grant_write
        self.token_requests: list[dict] = []
        self.api_calls: list[tuple[str, str, str]] = []

    def claims(self, token: str) -> dict:
        # Signed with the App's key; times are checked against the test clock below.
        options = {"verify_exp": False, "verify_iat": False}
        claims = jwt.decode(
            token, self.public_key, algorithms=["RS256"], options=options
        )
        assert claims["exp"] - claims["iat"] <= 600
        return claims

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        auth = request.headers["authorization"].removeprefix("Bearer ")
        if path == f"/repos/{REPO}/installation":
            assert self.claims(auth)["iss"] == "12345"
            return httpx2.Response(200, json={"id": 777})
        if path == "/app/installations/777/access_tokens":
            self.claims(auth)
            body = json.loads(request.content)
            self.token_requests.append(body)
            if body["permissions"].get("actions") == "write" and not self.grant_write:
                return httpx2.Response(422, json={"message": "permissions not granted"})
            scope = "write" if "issues" in body["permissions"] else "read"
            n = len(self.token_requests)
            return httpx2.Response(
                201,
                json={
                    "token": f"{scope}-token-{n}",
                    "expires_at": "2026-12-13T13:00:00Z",
                },
            )
        self.api_calls.append((request.method, path, auth))
        return httpx2.Response(200, json={})


class ScopedTokenTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        pem, public = private_key()
        noon = datetime(2026, 12, 13, 12, tzinfo=timezone.utc).timestamp()
        self.clock = Clock(noon)  # tokens from FakeApp expire at 13:00
        self.app = FakeApp(public)
        self.http = httpx2.AsyncClient(transport=httpx2.MockTransport(self.app))
        auth = AppInstallationAuth(12345, pem, REPO, CICD_PERMISSIONS, clock=self.clock)
        self.github = GitHubClient(REPO, auth, http=self.http)

    async def asyncTearDown(self) -> None:
        await self.http.aclose()

    async def test_reads_and_writes_use_different_tokens(self) -> None:
        await self.github.get_json(f"/repos/{REPO}/actions/runs")
        await self.github.send(
            "POST", f"/repos/{REPO}/actions/runs/1/rerun-failed-jobs"
        )
        await self.github.get_json(f"/repos/{REPO}/actions/runs")  # cached read token
        self.assertEqual(
            [call[2] for call in self.app.api_calls],
            ["read-token-1", "write-token-2", "read-token-1"],
        )
        read, write = (request["permissions"] for request in self.app.token_requests)
        self.assertEqual(read, CICD_PERMISSIONS["read"])
        self.assertNotIn("write", read.values())
        self.assertEqual((write["actions"], write["issues"]), ("write", "write"))
        for request in self.app.token_requests:
            self.assertEqual(request["repositories"], ["loan-manager"])

    async def test_tokens_are_renewed_before_they_expire(self) -> None:
        await self.github.get_json("/x")
        self.clock.now += 3600 - 200  # within 5 minutes of expiry
        await self.github.get_json("/x")
        self.assertEqual(
            [c[2] for c in self.app.api_calls], ["read-token-1", "read-token-2"]
        )

    async def test_missing_write_permission_keeps_reads_working(self) -> None:
        self.app.grant_write = False
        with self.assertRaises(OpsError) as refused:
            await self.github.send("POST", f"/repos/{REPO}/actions/runs/1/cancel")
        self.assertIs(refused.exception.code, ErrorCode.UPSTREAM_PERMISSION_DENIED)
        self.assertIn(
            "accept the change on the installation", refused.exception.remediation
        )
        await self.github.get_json(f"/repos/{REPO}/actions/runs")
        self.assertEqual(self.app.api_calls[-1][2], "read-token-2")


if __name__ == "__main__":
    unittest.main()
