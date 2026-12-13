"""Test doubles: a fake GitHub and GHCR that serve responses recorded from item 2's runs.

Fixtures in fixtures/github were recorded from the real API on 2026-12-13:
run #1 (PR #2, three failed jobs), run #2 (PR #2, green) and run #3 (master,
pushed images). File contents (docs, workflows) come from this checkout.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
from starlette.applications import Starlette

from ops.common.cache import TTLCache
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.keys import key_digest, new_key
from ops.servers.cicd.registry import RegistryClient
from ops.servers.cicd.service import CicdService

FIXTURES = Path(__file__).parent / "fixtures" / "github"
REPO_ROOT = Path(__file__).resolve().parents[2]
REPO = "cmalili/loan-manager"
API = f"/repos/{REPO}"
MASTER_SHA = "3f349fe018191d9c6263d6ea3e219049a318b651"
# Digests Christopher's anonymous `docker pull` reported for the master images.
DIGESTS = {
    "loan-manager-backend": "sha256:3b1ed157cd8df94c8f5cc3845627fed7ff2cd1709c0a729a09bda382891a040c",
    "loan-manager-frontend": "sha256:04a74ea80e9b6f7cbd76bb25292d0aa257ef99462d193b33136d0ac90edc7bd8",
}
FAILED_RUN = 49112021791
GREEN_PR_RUN = 49112288030
MASTER_RUN = 49122386754


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class Clock:
    def __init__(self, now: float = 1_765_640_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeGitHub:
    """httpx2.MockTransport handler for api.github.com, githubstatus.com and ghcr.io."""

    def __init__(self) -> None:
        self.down = False  # simulate GitHub's API being unreachable
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "www.githubstatus.com":
            return httpx2.Response(
                200,
                json={
                    "status": {
                        "indicator": "major",
                        "description": "Major Service Outage",
                    }
                },
            )
        if host == "ghcr.io":
            return self._registry(request)
        if host == "logs.example":
            job_id = path.rsplit("/", 1)[-1]
            return httpx2.Response(
                200, text=(FIXTURES / f"log_{job_id}.txt").read_text(encoding="utf-8")
            )
        if self.down:
            raise httpx2.ConnectError("connection refused", request=request)
        assert request.headers.get("authorization") == "Bearer test-token"
        return self._api(request, path)

    def _api(self, request: httpx2.Request, path: str) -> httpx2.Response:
        params = request.url.params
        if (
            path == f"{API}/actions/runs"
            or path == f"{API}/actions/workflows/ci.yml/runs"
        ):
            runs = fixture("runs_all.json")["workflow_runs"]
            for field in ("branch", "head_sha", "event"):
                if field in params:
                    key = "head_branch" if field == "branch" else field
                    runs = [run for run in runs if run[key] == params[field]]
            runs = runs[: int(params.get("per_page", 30))]
            return httpx2.Response(
                200, json={"total_count": len(runs), "workflow_runs": runs}
            )
        parts = path.removeprefix(API + "/").split("/")
        try:
            if parts[:2] == ["actions", "runs"] and len(parts) == 3:
                return httpx2.Response(200, json=fixture(f"run_{parts[2]}.json"))
            if parts[:2] == ["actions", "runs"] and parts[3] in ("jobs", "artifacts"):
                return httpx2.Response(200, json=fixture(f"{parts[3]}_{parts[2]}.json"))
        except FileNotFoundError:
            return httpx2.Response(404, json={"message": "Not Found"})
        if parts[:2] == ["actions", "jobs"] and parts[3:] == ["logs"]:
            if not (FIXTURES / f"log_{parts[2]}.txt").exists():
                return httpx2.Response(404, json={"message": "Not Found"})
            return httpx2.Response(
                302, headers={"location": f"https://logs.example/job/{parts[2]}"}
            )
        if parts == ["pulls", "2"]:
            return httpx2.Response(200, json=fixture("pull_2.json"))
        if parts[0] == "commits" and MASTER_SHA.startswith(parts[1]):
            return httpx2.Response(200, json=fixture("commit_3f349fe.json"))
        if parts == ["actions", "workflows"]:
            return httpx2.Response(200, json=fixture("workflows.json"))
        if parts[0] == "contents":
            assert request.url.params.get("ref") == "master"
            file = REPO_ROOT / "/".join(parts[1:])
            if file.is_file():
                return httpx2.Response(200, text=file.read_text(encoding="utf-8"))
        return httpx2.Response(404, json={"message": "Not Found"})

    def _registry(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(200, json={"token": "anonymous-pull-token"})
        _, _, owner, image, _, tag = request.url.path.split("/")
        assert request.headers["authorization"] == "Bearer anonymous-pull-token"
        if owner == "cmalili" and tag == MASTER_SHA and image in DIGESTS:
            return httpx2.Response(
                200, headers={"docker-content-digest": DIGESTS[image]}
            )
        return httpx2.Response(404, json={"errors": [{"code": "MANIFEST_UNKNOWN"}]})


def make_service(
    fake: FakeGitHub | None = None, clock: Clock | None = None
) -> CicdService:
    fake = fake or FakeGitHub()
    clock = clock or Clock()
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(fake))
    github = GitHubClient(REPO, StaticTokenAuth("test-token"), http=http)
    registry = RegistryClient("cmalili", http=http, clock=clock)
    return CicdService(
        github,
        registry,
        default_branch="master",
        images=list(DIGESTS),
        cache=TTLCache(clock=clock),
        clock=clock,
    )


@asynccontextmanager
async def running_app(server: Any) -> AsyncIterator[Starlette]:
    """The server's HTTP app, configured as in __main__, with its lifespan running."""
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, host="127.0.0.1"
    )
    async with app.router.lifespan_context(app):
        yield app


def http_client(
    app: Starlette, headers: dict[str, str] | None = None
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://127.0.0.1:18101",
        headers=headers,
    )


POLICY_FILE = REPO_ROOT / "ops" / "policy.yaml"


def write_identities(directory: Path, names: list[str]) -> dict[str, str]:
    """Make a key per identity and an identities file with their hashes. Returns name -> key."""
    keys = {name: new_key() for name in names}
    entries = [
        {"name": name, "key_sha256": key_digest(key)} for name, key in keys.items()
    ]
    path = directory / "identities.json"
    path.write_text(json.dumps({"identities": entries}))
    path.chmod(0o600)
    return keys


def error_of(result: Any) -> dict[str, Any]:
    """The structured error inside an MCP tool result."""
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]
