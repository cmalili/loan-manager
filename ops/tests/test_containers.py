"""Item 10a: the containers server, its deploys and their health gate.

A fake Docker daemon, a fake GitHub and a fake staging web answer like the
real ones; deployments and approvals use a real ops store (store_support).
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2

from ops.common import deployments
from ops.common.approvals import Subject, save_request, title, used
from ops.common.auth import KeyVerifier, load_identities
from ops.common.docker import DockerClient, demux
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.console.call import run
from ops.servers.containers.config import ContainersSettings
from ops.servers.containers.server import build_server
from ops.servers.containers.service import ContainersService
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import POLICY_FILE, REPO, iso, running_app, write_identities

A, B, BROKEN, BRANCH = "a" * 40, "b" * 40, "c" * 40, "d" * 40
URL = "http://127.0.0.1:18104/mcp"
SECRETS = {
    "staging-db.password": "db-pass-1234567890",  # gitleaks:allow (a test value)
    "staging-auth.secret": "auth-secret-" + "x" * 40,
    "staging-smoke.password": "smoke-pass-12345",  # gitleaks:allow (a test value)
}


def mux(stream: int, data: bytes) -> bytes:
    return struct.pack(">BxxxL", stream, len(data)) + data


class FakeDocker:
    """Containers, images and exec, the way the Engine API answers."""

    def __init__(self) -> None:
        self.containers: dict[str, dict[str, Any]] = {}
        self.missing_images: set[str] = set()
        self.job_exit: dict[str, int] = {}
        self.job_logs: dict[str, str] = {}
        self.borrowers = 0
        self.service_logs = (
            "GET /ready 200\npassword=hunter2 leaked by a bad log line\n"
        )
        self.pull_gate: asyncio.Event | None = None
        self.pulled: list[str] = []
        self.jobs_run: list[str] = []
        self._execs: dict[str, list[str]] = {}
        self.containers["lmops-staging-db"] = {
            "Id": "db",
            "Name": "/lmops-staging-db",
            "Config": {
                "Image": "postgres",
                "Labels": {"lmops.managed-by": "terraform"},
                "Env": [],
            },
            "State": {"Status": "running", "Health": {"Status": "healthy"}},
        }

    def add_service(self, service: str, sha: str, deployment: int = 1) -> None:
        name = f"lmops-staging-{service}"
        self.containers[name] = {
            "Id": name,
            "Name": f"/{name}",
            "Config": {
                "Image": f"ghcr.io/cmalili/loan-manager-{service}:{sha}",
                "Labels": {
                    "lmops.service": service,
                    "lmops.sha": sha,
                    "lmops.deployment": str(deployment),
                },
                "Env": [],
            },
            "State": {
                "Status": "running",
                "Health": {"Status": "healthy"},
                "StartedAt": "now",
            },
        }

    def sha(self, service: str) -> str | None:
        found = self.containers.get(f"lmops-staging-{service}")
        if not found or found["State"]["Status"] != "running":
            return None
        return found["Config"]["Labels"].get("lmops.sha")

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        url = urlsplit(str(request.url))
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = url.path.strip("/").split("/")
        method = request.method

        if parts == ["version"]:
            return httpx2.Response(
                200,
                json={
                    "Version": "29.1.3",
                    "ApiVersion": "1.52",
                    "Components": [{"Name": "rootlesskit"}],
                },
            )
        if parts == ["containers", "create"]:
            name = query["name"]
            if name in self.containers:
                return httpx2.Response(409, json={"message": f"name {name} in use"})
            body = json.loads(request.content)
            self.containers[name] = {
                "Id": name,
                "Name": f"/{name}",
                "Config": {
                    "Image": body["Image"],
                    "Labels": body.get("Labels", {}),
                    "Env": body.get("Env", []),
                    "Cmd": body.get("Cmd"),
                },
                "HostConfig": body.get("HostConfig", {}),
                "State": {"Status": "created"},
            }
            return httpx2.Response(201, json={"Id": name})
        if parts[:1] == ["containers"] and len(parts) >= 2:
            name = parts[1]
            found = self.containers.get(name)
            action = parts[2] if len(parts) > 2 else None
            if method == "DELETE":
                self.containers.pop(name, None)
                return httpx2.Response(204)
            if found is None:
                return httpx2.Response(
                    404, json={"message": f"No such container: {name}"}
                )
            if action == "json":
                return httpx2.Response(200, json=found)
            if action == "start":
                found["State"] = {"Status": "running", "StartedAt": "now"}
                if "lmops.service" in found["Config"]["Labels"]:
                    found["State"]["Health"] = {"Status": "healthy"}
                return httpx2.Response(204)
            if action == "stop":
                found["State"] = {"Status": "exited"}
                return httpx2.Response(204)
            if action == "rename":
                new = query["name"]
                self.containers[new] = self.containers.pop(name)
                self.containers[new]["Name"] = f"/{new}"
                return httpx2.Response(204)
            if action == "wait":
                job = found["Config"]["Labels"].get("lmops.job", "")
                self.jobs_run.append(job)
                code = self.job_exit.get(job, 0)
                if job == "seed" and code == 0:
                    self.borrowers = 8
                found["State"] = {"Status": "exited"}
                return httpx2.Response(200, json={"StatusCode": code})
            if action == "logs":
                job = found["Config"]["Labels"].get("lmops.job")
                text = self.job_logs.get(job, "done\n") if job else self.service_logs
                return httpx2.Response(200, content=mux(1, text.encode()))
            if action == "exec":
                exec_id = f"exec-{len(self._execs) + 1}"
                self._execs[exec_id] = json.loads(request.content)["Cmd"]
                return httpx2.Response(201, json={"Id": exec_id})
        if parts[:1] == ["exec"]:
            cmd = self._execs[parts[1]]
            if parts[2] == "json":
                return httpx2.Response(200, json={"ExitCode": 0})
            if cmd[0] == "pg_dump":
                return httpx2.Response(200, content=mux(1, b"PGDMP fake dump"))
            return httpx2.Response(200, content=mux(1, f"{self.borrowers}\n".encode()))
        if parts == ["images", "create"]:
            if self.pull_gate is not None:
                await self.pull_gate.wait()
            reference = f"{query['fromImage']}:{query['tag']}"
            if reference in self.missing_images:
                return httpx2.Response(200, content=b'{"error": "manifest unknown"}\n')
            self.pulled.append(reference)
            return httpx2.Response(
                200, content=b'{"status": "Pulling"}\n{"status": "Done"}\n'
            )
        return httpx2.Response(
            404, json={"message": f"fake docker: {method} {url.path}"}
        )


class FakeWeb:
    """Staging's backend and frontend, answering for whichever commit runs."""

    def __init__(self, docker: FakeDocker) -> None:
        self.docker = docker
        self.not_ready: set[str] = set()
        self.broken_borrowers: set[str] = set()
        self.dropped = False  # uvicorn closes the connection after an unhandled error

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        url = urlsplit(str(request.url))
        if url.port == 13000:
            if self.docker.sha("frontend") is None:
                raise httpx2.ConnectError("refused", request=request)
            return httpx2.Response(200, text="<html>login</html>")
        sha = self.docker.sha("backend")
        if sha is None:
            raise httpx2.ConnectError("refused", request=request)
        path = url.path
        if path == "/health":
            return httpx2.Response(200, json={"status": "ok"})
        if path == "/ready":
            return httpx2.Response(503 if sha in self.not_ready else 200, json={})
        if path == "/api/v1/auth/login":
            body = json.loads(request.content)
            if body["password"] != SECRETS["staging-smoke.password"]:
                return httpx2.Response(401, json={"detail": "bad"})
            return httpx2.Response(200, json={"access_token": "token"})
        if self.dropped:
            self.dropped = False
            raise httpx2.RemoteProtocolError(
                "Server disconnected without sending a response.", request=request
            )
        if path == "/api/v1/borrowers/":
            if sha in self.broken_borrowers:
                self.dropped = True
                return httpx2.Response(500, json={"detail": "Internal Server Error"})
            names = [
                f"Staging Borrower {i:02d} (fake)"
                for i in range(1, self.docker.borrowers + 1)
            ]
            return httpx2.Response(200, json=[{"full_name": n} for n in names])
        if path.startswith("/api/v1/reports/"):
            return httpx2.Response(200, json=[] if "overdue" in path else {})
        return httpx2.Response(404)


class FakeGitHub:
    """Commits, master's history, CI results and approval runs."""

    def __init__(self) -> None:
        self.master = [A, B, BROKEN]  # oldest first; all on master
        self.branch = [BRANCH]  # a test branch off A
        self.ci = {A: "success", B: "success", BROKEN: "success", BRANCH: "success"}
        self.files: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.commit_list: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.runs: dict[int, dict[str, Any]] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        url = urlsplit(str(request.url))
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path.removeprefix(f"/repos/{REPO}")
        parts = path.strip("/").split("/")
        if parts[0] == "contents":
            # Files on the default branch, as this checkout has them (item 13a:
            # the runbooks).
            found = Path(__file__).resolve().parents[2] / "/".join(parts[1:])
            if query.get("ref") != "master" or not found.is_file():
                return httpx2.Response(404, json={"message": "Not Found"})
            return httpx2.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(found.read_bytes()).decode(),
                },
            )
        if parts[0] == "commits" and len(parts) == 2:
            if parts[1] in self.master + self.branch:
                return httpx2.Response(200, json={"sha": parts[1]})
            return httpx2.Response(404, json={"message": "Not Found"})
        if parts[0] == "compare":
            base, head = parts[1].split("...")
            head = self.master[-1] if head == "master" else head
            if base == head:
                status = "identical"
            elif base in self.master and head in self.master:
                status = (
                    "ahead"
                    if self.master.index(head) > self.master.index(base)
                    else "behind"
                )
            else:
                status = "diverged"
            return httpx2.Response(
                200,
                json={
                    "status": status,
                    "files": self.files.get((base, head), []),
                    "commits": self.commit_list.get((base, head), []),  # oldest first
                },
            )
        if parts[:3] == ["actions", "workflows", "ci.yml"]:
            sha = query.get("head_sha")
            state = self.ci.get(sha)
            runs = (
                []
                if state is None
                else [
                    {
                        "status": "running" if state == "running" else "completed",
                        "conclusion": None if state == "running" else state,
                        "created_at": "2026-12-19T10:00:00Z",
                        "head_sha": sha,
                    }
                ]
            )
            return httpx2.Response(
                200, json={"workflow_runs": runs, "total_count": len(runs)}
            )
        if parts[:2] == ["actions", "runs"]:
            run_id = int(parts[2])
            if len(parts) == 4 and parts[3] == "approvals":
                return httpx2.Response(200, json=self.reviews.get(run_id, []))
            return httpx2.Response(200, json=self.runs[run_id])
        return httpx2.Response(404, json={"message": f"fake github: {path}"})

    def approval(
        self, run_id: int, request_id: str, subject: Subject, state: str = "approved"
    ) -> None:
        self.runs[run_id] = {
            "id": run_id,
            "path": ".github/workflows/approval.yml",
            "event": "workflow_dispatch",
            "head_branch": "master",
            "actor": {"login": "lm-ops-cicd[bot]"},
            "display_title": title(request_id, subject),
            "status": "completed",
            "conclusion": "success",
            "created_at": iso(datetime.now(timezone.utc)),
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
        }
        self.reviews[run_id] = [
            {
                "state": state,
                "user": {"login": "cmalili"},
                "environments": [{"name": "staging-approval"}],
            }
        ]


class FakeRegistry:
    def __init__(self) -> None:
        self.missing: set[tuple[str, str]] = set()

    async def digest(self, image: str, tag: str) -> str | None:
        return None if (image, tag) in self.missing else f"sha256:{tag[:12]}"

    async def aclose(self) -> None:
        pass


def settings_for(tmp: Path, store_settings: Any) -> ContainersSettings:
    secrets = tmp / "secrets"
    secrets.mkdir(mode=0o700)
    for name, value in SECRETS.items():
        (secrets / name).write_text(value + "\n")
        (secrets / name).chmod(0o600)
    return ContainersSettings(
        host="127.0.0.1",
        port=18104,
        repo=REPO,
        default_branch="master",
        app_id=None,
        app_key_file=None,
        token_file=None,
        identities_file=tmp / "identities.json",
        policy_file=POLICY_FILE,
        audit_dir=tmp / "audit",
        audit_retention_days=90,
        log_level="info",
        store=store_settings,
        docker_host="unix:///tmp/fake-docker.sock",
        secrets_dir=secrets,
        backup_dir=tmp / "backups",
        backups_kept=3,
        ready_timeout_s=9,
        images={
            "backend": "ghcr.io/cmalili/loan-manager-backend",
            "frontend": "ghcr.io/cmalili/loan-manager-frontend",
        },
    )


@needs_store
class ContainersTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = Path(self._tmp.name)
        self.tmp = tmp
        self.keys = write_identities(
            tmp,
            [
                "deployment-agent-staging",
                "operator-console",
                "monitoring-agent-staging",
                "incident-agent-staging",
            ],
        )
        self.policy = Policy.from_file(POLICY_FILE)
        self.settings = settings_for(tmp, self.store_settings)
        self.docker = FakeDocker()
        self.web = FakeWeb(self.docker)
        self.github = FakeGitHub()
        self.registry = FakeRegistry()

        async def no_sleep(_: float) -> None:
            await asyncio.sleep(0)

        self.service = ContainersService(
            self.settings,
            docker=DockerClient(
                "unix:///tmp/fake.sock", transport=httpx2.MockTransport(self.docker)
            ),
            github=GitHubClient(
                REPO,
                StaticTokenAuth("t"),
                http=httpx2.AsyncClient(transport=httpx2.MockTransport(self.github)),
            ),
            registry=self.registry,  # type: ignore[arg-type]
            store=self.store,
            policy=lambda: self.policy,
            http=httpx2.AsyncClient(transport=httpx2.MockTransport(self.web)),
            sleep=no_sleep,
            poll_s=3,
        )
        self.server = build_server(
            self.service,
            verifier=KeyVerifier(load_identities(tmp / "identities.json")),
            policy=lambda: self.policy,
            guard=WriteGuard(self.store, "containers", lambda: self.policy),
        )

    async def asyncTearDown(self) -> None:
        await self.service.wait_idle()
        await super().asyncTearDown()

    async def call(
        self, app: Any, who: str, tool: str, **arguments: Any
    ) -> tuple[int, Any]:
        return await run(
            URL,
            self.keys[who],
            "call",
            tool,
            arguments,
            transport=httpx2.ASGITransport(app=app),
        )

    async def deployed(self, sha: str) -> None:
        """Staging already runs `sha`, from an earlier successful deployment."""
        deployment = await deployments.start(
            self.store,
            kind="deploy",
            sha=sha,
            previous_sha=None,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )
        assert deployment is not None
        await deployments.finish(self.store, deployment, "succeeded", None)
        self.docker.add_service("backend", sha, deployment)
        self.docker.add_service("frontend", sha, deployment)
        self.docker.borrowers = 8

    async def approve(self, action: str, sha: str, run_id: int = 900) -> None:
        subject = Subject(action, f"commit:{sha}", sha)
        request_id = f"apr-{run_id:012x}"
        await save_request(
            self.store,
            request_id,
            subject,
            run_id=run_id,
            url=None,
            requested_by="deployment-agent-staging",
            correlation_id=None,
            risk_score=None,
        )
        self.github.approval(run_id, request_id, subject)

    async def finished(self, deployment_id: int) -> deployments.Deployment:
        await self.service.wait_idle()
        found = await deployments.get(self.store, deployment_id)
        assert found is not None
        return found

    # ---- the first deploy ------------------------------------------------------

    async def test_the_first_deploy_needs_an_approval_then_runs_every_step(
        self,
    ) -> None:
        self.docker.job_logs["migrate"] = (
            "INFO  [alembic.runtime.migration] Running upgrade  -> 0001, initial\n"
            "INFO  [alembic.runtime.migration] Running upgrade 0001 -> 0002, auth\n"
        )
        async with running_app(self.server) as app:
            _, plan = await self.call(
                app, "deployment-agent-staging", "plan_deploy", sha=A
            )
            self.assertEqual(plan["blockers"], [])
            self.assertTrue(plan["needs_approval"])
            self.assertIn("first deploy", plan["approval_reasons"][0])

            code, refused = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=A,
                reason="first deploy",
            )
            self.assertEqual((code, refused["error"]["code"]), (1, "APPROVAL_REQUIRED"))
            self.assertIn("first deploy", refused["error"]["message"])
            self.assertIn("commit:" + A, refused["error"]["remediation"])

            await self.approve("deploy", A)
            code, started = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=A,
                reason="first deploy",
            )
            self.assertEqual(code, 0, started)
            done = await self.finished(started["deployment_id"])
            code, status = await self.call(
                app, "monitoring-agent-staging", "get_service_status"
            )

        self.assertEqual(done.status, "succeeded", done.error)
        self.assertEqual(done.approval_run_id, 900)
        self.assertEqual(
            [s["name"] for s in done.steps],
            ["backup", "pull", "migrate", "seed", "switch", "ready", "smoke", "finish"],
        )
        self.assertTrue(all(s["status"] == "ok" for s in done.steps), done.steps)
        self.assertEqual(self.docker.jobs_run, ["migrate", "smoke-user", "seed"])
        self.assertEqual(
            next(s for s in done.steps if s["name"] == "migrate")["detail"],
            "alembic upgrade head: 2 migration(s) applied",
        )
        self.assertEqual(self.docker.sha("backend"), A)
        self.assertEqual(self.docker.sha("frontend"), A)
        config = self.docker.containers["lmops-staging-backend"]
        self.assertEqual(
            config["HostConfig"]["PortBindings"]["8000/tcp"],
            [{"HostIp": "127.0.0.1", "HostPort": "18000"}],
        )
        self.assertIn("APP_ENV=staging", config["Config"]["Env"])
        self.assertIn("METRICS_PORT=9100", config["Config"]["Env"])
        self.assertIn("METRICS_ADDR=0.0.0.0", config["Config"]["Env"])
        self.assertNotIn("9100/tcp", config["HostConfig"]["PortBindings"])
        self.assertEqual(
            self.docker.containers["lmops-staging-frontend"]["Config"]["Env"], []
        )
        self.assertTrue(status["in_sync"])
        self.assertEqual(status["desired_sha"], A)
        [backup] = list((self.tmp / "backups").glob("staging-*.dump"))
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup.read_bytes(), b"PGDMP fake dump")
        # No secret in anything a tool returned or the deployment recorded.
        recorded = (
            json.dumps(done.steps)
            + json.dumps(status)
            + json.dumps(plan)
            + (done.error or "")
        )
        for secret in SECRETS.values():
            self.assertNotIn(secret, recorded)

    # ---- routine deploys, the health gate and the revert ---------------------------

    async def test_a_routine_deploy_on_master_needs_no_approval(self) -> None:
        await self.deployed(A)
        self.github.files[(A, B)] = [
            {
                "filename": "frontend/app/page.tsx",
                "status": "modified",
                "additions": 3,
                "deletions": 1,
            }
        ]
        async with running_app(self.server) as app:
            code, started = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="master is green",
            )
        self.assertEqual(code, 0, started)
        self.assertFalse(started["plan"]["needs_approval"])
        done = await self.finished(started["deployment_id"])
        self.assertEqual(done.status, "succeeded", done.error)
        self.assertEqual((done.previous_sha, self.docker.sha("backend")), (A, B))
        self.assertNotIn("lmops-staging-backend-previous", self.docker.containers)
        self.assertNotIn("seed", self.docker.jobs_run)  # the data was there already

    async def test_a_deploy_that_fails_its_smoke_test_puts_the_previous_version_back(
        self,
    ) -> None:
        await self.deployed(A)
        self.web.broken_borrowers.add(BROKEN)
        self.github.master = [A, BROKEN]
        self.docker.service_logs = (
            "GET /api/v1/borrowers/ 500\n"
            "AttributeError: 'NoneType' object has no attribute 'strip'\n"
            f"smoke password {SECRETS['staging-smoke.password']} printed by mistake\n"
        )
        async with running_app(self.server) as app:
            code, started = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=BROKEN,
                reason="master is green",
            )
            self.assertEqual(code, 0, started)
            done = await self.finished(started["deployment_id"])
            _, report = await self.call(
                app,
                "deployment-agent-staging",
                "get_deployment_status",
                deployment_id=done.id,
            )
        self.assertEqual(done.status, "reverted")
        self.assertIn("smoke failed", done.error)
        self.assertIn("smoke: borrowers: HTTP 500", done.error)
        # The next read went out again on a fresh connection.
        self.assertNotIn("RemoteProtocolError", done.error)
        names = [(s["name"], s["status"]) for s in done.steps]
        self.assertIn(("smoke", "failed"), names)
        self.assertEqual(names[-1], ("revert", "ok"))
        revert = done.steps[-1]["detail"]
        self.assertIn("'NoneType' object has no attribute 'strip'", revert)
        self.assertNotIn(SECRETS["staging-smoke.password"], revert)
        self.assertEqual(self.docker.sha("backend"), A)
        self.assertEqual(self.docker.sha("frontend"), A)
        info = report["deployments"][0]
        self.assertIn(f"{A[:12]} is back", info["summary"])
        current = await deployments.current(self.store)
        self.assertEqual(current.sha, A)  # desired state unchanged

    async def test_a_backend_that_never_gets_ready_is_reverted_too(self) -> None:
        await self.deployed(A)
        self.web.not_ready.add(B)
        async with running_app(self.server) as app:
            _, started = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="master is green",
            )
        done = await self.finished(started["deployment_id"])
        self.assertEqual(done.status, "reverted")
        self.assertIn("ready failed: not ready after 9 s", done.error)
        self.assertEqual(self.docker.sha("backend"), A)

    async def test_a_failed_migration_switches_nothing(self) -> None:
        await self.deployed(A)
        self.docker.job_exit["migrate"] = 1
        self.docker.job_logs["migrate"] = (
            "sqlalchemy.exc.ProgrammingError: column exists\nDATABASE_URL=postgresql://loan_manager:db-pass-1234567890@postgres\n"  # gitleaks:allow (a test value)
        )
        async with running_app(self.server) as app:
            _, started = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="master is green",
            )
        done = await self.finished(started["deployment_id"])
        self.assertEqual(done.status, "failed")
        self.assertIn("migrate failed: alembic upgrade head exited 1", done.error)
        self.assertIn("Nothing was switched", done.error)
        self.assertNotIn(
            SECRETS["staging-db.password"], json.dumps(done.steps) + done.error
        )
        self.assertNotIn("switch", [s["name"] for s in done.steps])
        self.assertEqual(self.docker.sha("backend"), A)

    # ---- blockers, approvals, the lock ---------------------------------------------

    async def test_blockers_refuse_the_deploy(self) -> None:
        await self.deployed(A)
        self.github.ci[B] = "failure"
        self.registry.missing.add(("loan-manager-frontend", B))
        async with running_app(self.server) as app:
            _, plan = await self.call(
                app, "deployment-agent-staging", "plan_deploy", sha=B
            )
            code, refused = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="try anyway",
            )
        self.assertEqual(len(plan["blockers"]), 2)
        self.assertEqual((code, refused["error"]["code"]), (1, "CONFLICT"))
        self.assertIn("CI for", refused["error"]["message"])
        self.assertIn("no frontend image", refused["error"]["message"])
        self.assertEqual(await deployments.running(self.store), None)

    async def test_a_branch_commit_needs_an_approval(self) -> None:
        await self.deployed(A)
        async with running_app(self.server) as app:
            _, plan = await self.call(
                app, "deployment-agent-staging", "plan_deploy", sha=BRANCH
            )
            code, refused = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=BRANCH,
                reason="test",
            )
        self.assertFalse(plan["on_master"])
        self.assertIn("not on master", plan["approval_reasons"])
        self.assertEqual(refused["error"]["code"], "APPROVAL_REQUIRED")

    async def test_risky_changes_need_an_approval(self) -> None:
        await self.deployed(A)
        self.github.files[(A, B)] = [
            {
                "filename": "backend/alembic/versions/0003_add_column.py",
                "status": "added",
                "additions": 20,
                "deletions": 0,
            }
        ]
        self.github.commit_list[(A, B)] = [
            {"sha": "1" * 40, "commit": {"message": "Prepare the migration\n\nWhy."}},
            {"sha": B, "commit": {"message": "Add a column\x1b[31m (#18)\nmore"}},
        ]
        self.docker.job_logs["migrate"] = (
            "INFO  [alembic.runtime.migration] Will assume transactional DDL.\n"
            "INFO  [alembic.runtime.migration] Running upgrade 0002 -> 0003, add column\n"
        )
        async with running_app(self.server) as app:
            _, plan = await self.call(
                app, "deployment-agent-staging", "plan_deploy", sha=B
            )
            code, refused = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="migrate",
            )
            await self.approve("deploy", B, run_id=901)
            code, started = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="migrate",
            )
            again_code, again = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="again",
            )
        self.assertEqual(
            plan["migrations"], ["backend/alembic/versions/0003_add_column.py"]
        )
        self.assertEqual((plan["risk"]["score"], plan["risk"]["level"]), (4, "medium"))
        self.assertEqual(refused["error"]["code"], "APPROVAL_REQUIRED")
        self.assertEqual(code, 0, started)
        done = await self.finished(started["deployment_id"])
        self.assertEqual((done.status, done.approval_run_id), ("succeeded", 901))
        self.assertEqual(
            next(s for s in done.steps if s["name"] == "migrate")["detail"],
            "alembic upgrade head: 1 migration(s) applied",
        )
        self.assertEqual(
            plan["changed_files"], ["backend/alembic/versions/0003_add_column.py"]
        )
        self.assertEqual(
            plan["commits"],
            [
                {"sha": B[:12], "title": "Add a column?[31m (#18)"},
                {"sha": "1" * 12, "title": "Prepare the migration"},
            ],
        )
        # One approval, one deploy: the second call is refused (running, or used).
        self.assertEqual(again_code, 1)
        self.assertIn(again["error"]["code"], ("CONFLICT", "APPROVAL_REQUIRED"))

    async def test_one_deployment_at_a_time(self) -> None:
        await self.deployed(A)
        self.docker.pull_gate = asyncio.Event()
        async with running_app(self.server) as app:
            _, first = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="first",
            )
            code, second = await self.call(
                app,
                "deployment-agent-staging",
                "deploy_application",
                sha=B,
                reason="second",
            )
            self.docker.pull_gate.set()
        self.assertEqual((code, second["error"]["code"]), (1, "CONFLICT"))
        self.assertIn(
            f"deployment #{first['deployment_id']} is running",
            second["error"]["message"],
        )
        done = await self.finished(first["deployment_id"])
        self.assertEqual(done.status, "succeeded")

    async def test_an_interrupted_deployment_releases_the_lock(self) -> None:
        await self.deployed(A)
        stale = await deployments.start(
            self.store,
            kind="deploy",
            sha=B,
            previous_sha=A,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )
        async with running_app(self.server) as app:
            _, plan = await self.call(
                app, "deployment-agent-staging", "plan_deploy", sha=B
            )
        self.assertEqual(plan["blockers"], [])
        old = await deployments.get(self.store, stale)
        self.assertEqual(old.status, "failed")
        self.assertIn("interrupted", old.error)

    async def test_an_interrupted_switch_puts_the_old_containers_back(self) -> None:
        await self.deployed(A)
        await deployments.start(
            self.store,
            kind="deploy",
            sha=B,
            previous_sha=A,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )
        # The server stopped right after renaming the old backend.
        old = self.docker.containers.pop("lmops-staging-backend")
        old["State"] = {"Status": "exited"}
        self.docker.containers["lmops-staging-backend-previous"] = old
        async with running_app(self.server) as app:
            await self.call(app, "deployment-agent-staging", "plan_deploy", sha=B)
        self.assertEqual(self.docker.sha("backend"), A)
        self.assertNotIn("lmops-staging-backend-previous", self.docker.containers)

    async def test_going_back_is_a_rollback_not_a_deploy(self) -> None:
        await self.deployed(B)
        async with running_app(self.server) as app:
            _, plan = await self.call(
                app, "deployment-agent-staging", "plan_deploy", sha=A
            )
        self.assertEqual(plan["direction"], "back")
        self.assertTrue(any("rollback_application" in b for b in plan["blockers"]))

    async def test_rollbacks_always_need_an_approval_and_a_deployed_target(
        self,
    ) -> None:
        await self.deployed(A)
        later = await deployments.start(
            self.store,
            kind="deploy",
            sha=B,
            previous_sha=A,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )
        await deployments.finish(self.store, later, "succeeded", None)
        self.docker.add_service("backend", B, later)
        self.docker.add_service("frontend", B, later)
        async with running_app(self.server) as app:
            _, never = await self.call(
                app, "operator-console", "plan_deploy", sha=BROKEN, kind="rollback"
            )
            code, refused = await self.call(
                app,
                "deployment-agent-staging",
                "rollback_application",
                sha=A,
                reason="B is bad",
            )
            # An approval isn't used up by a rollback that can't happen.
            await self.approve("rollback", BROKEN, run_id=904)
            blocked_code, blocked = await self.call(
                app,
                "deployment-agent-staging",
                "rollback_application",
                sha=BROKEN,
                reason="never deployed",
            )
            await self.approve("rollback", A, run_id=902)
            code2, started = await self.call(
                app,
                "deployment-agent-staging",
                "rollback_application",
                sha=A,
                reason="B is bad",
            )
        self.assertIn(
            f"{BROKEN[:12]} was never deployed successfully", never["blockers"]
        )
        self.assertEqual((code, refused["error"]["code"]), (1, "APPROVAL_REQUIRED"))
        self.assertEqual((blocked_code, blocked["error"]["code"]), (1, "CONFLICT"))
        self.assertIsNone(await used(self.store, 904))
        self.assertEqual(code2, 0, started)
        done = await self.finished(started["deployment_id"])
        self.assertEqual((done.status, done.kind), ("succeeded", "rollback"))
        self.assertNotIn("migrate", self.docker.jobs_run)
        self.assertEqual(self.docker.sha("backend"), A)

    # ---- who may do what ------------------------------------------------------------

    async def test_roles(self) -> None:
        await self.deployed(A)
        async with running_app(self.server) as app:
            _, monitor = await self.call(
                app,
                "monitoring-agent-staging",
                "deploy_application",
                sha=B,
                reason="no",
            )
            _, incident = await self.call(
                app, "incident-agent-staging", "plan_deploy", sha=B
            )
            _, operator = await self.call(
                app, "operator-console", "deploy_application", sha=B, reason="by hand"
            )
            await self.approve("deploy", B, run_id=903)
            code, started = await self.call(
                app, "operator-console", "deploy_application", sha=B, reason="by hand"
            )
        self.assertEqual(monitor["error"]["code"], "PERMISSION_DENIED")
        self.assertEqual(incident["error"]["code"], "PERMISSION_DENIED")
        self.assertEqual(operator["error"]["code"], "APPROVAL_REQUIRED")
        self.assertEqual(code, 0, started)
        done = await self.finished(started["deployment_id"])
        # The console's approval (taken by the middleware) covered the deploy.
        self.assertEqual((done.status, done.approval_run_id), ("succeeded", 903))

    # ---- reads -----------------------------------------------------------------------

    async def test_logs_are_redacted_and_health_runs_the_smoke_test(self) -> None:
        await self.deployed(A)
        async with running_app(self.server) as app:
            _, logs = await self.call(
                app,
                "incident-agent-staging",
                "get_service_logs",
                service="backend",
                lines=50,
            )
            _, health = await self.call(app, "incident-agent-staging", "check_health")
            self.docker.containers["lmops-staging-backend"]["Config"]["Labels"][
                "lmops.sha"
            ] = B
            _, status = await self.call(
                app, "incident-agent-staging", "get_service_status"
            )
        self.assertNotIn("hunter2", logs["text"])
        self.docker.service_logs = f"oops {SECRETS['staging-auth.secret']}\n"
        async with running_app(self.server) as app:
            _, again = await self.call(
                app,
                "incident-agent-staging",
                "get_service_logs",
                service="backend",
                lines=5,
            )
        self.assertEqual(again["text"], "oops [REDACTED]\n")
        self.assertTrue(health["ok"], health)
        self.assertEqual(
            [c["name"] for c in health["checks"]],
            [
                "backend /health",
                "backend /ready",
                "frontend /login",
                "smoke: log in",
                "smoke: borrowers",
                "smoke: overdue loans",
                "smoke: dashboard",
            ],
        )
        self.assertFalse(status["in_sync"])
        self.assertIn("Not in sync", status["summary"])

    async def test_backups_are_private_and_pruned(self) -> None:
        async with running_app(self.server) as app:
            for _ in range(4):
                code, backup = await self.call(
                    app, "deployment-agent-staging", "backup_database", reason="nightly"
                )
                self.assertEqual(code, 0, backup)
        files = list((self.tmp / "backups").glob("staging-*.dump"))
        self.assertEqual(len(files), 3)
        self.assertEqual((self.tmp / "backups").stat().st_mode & 0o777, 0o700)


class DemuxTests(unittest.TestCase):
    def test_split_frames(self) -> None:
        data = mux(1, b"out") + mux(2, b"err") + mux(1, b"put")
        self.assertEqual(demux(data), (b"output", b"err"))


class ExecTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_docker_to_record_the_exit_code(self) -> None:
        inspected = []

        def daemon(request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            if path.endswith("/exec"):
                return httpx2.Response(201, json={"Id": "e1"})
            if path.endswith("/start"):
                return httpx2.Response(200, content=mux(1, b"done"))
            inspected.append(path)
            if len(inspected) == 1:  # the output ended; the exit isn't recorded yet
                return httpx2.Response(200, json={"Running": True, "ExitCode": None})
            return httpx2.Response(200, json={"Running": False, "ExitCode": 3})

        client = DockerClient(
            "unix:///tmp/x.sock", transport=httpx2.MockTransport(daemon)
        )
        self.assertEqual(await client.exec("db", ["true"]), (3, "done", ""))
        self.assertEqual(len(inspected), 2)
        await client.aclose()


if __name__ == "__main__":
    unittest.main()
