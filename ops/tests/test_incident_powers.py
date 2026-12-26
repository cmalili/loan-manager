"""Item 13a: incident-only powers on the containers server, and the events around them.

The containers server reads the private incidents repository itself (D66):
the fake repository of test_monitoring_server stands in for GitHub there,
and the containers fakes of test_containers for Docker, staging and the main
repository. Restarts are deployments of kind 'restart' (D67), capped per
incident (D68); deploys wait while an incident is open (D69); a rollback is
only requested (D70); the monitoring server tells the incident agent about
other identities' timeline entries (D71).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx2

from ops.common import deployments
from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.docker import DockerClient
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.guard import WriteGuard
from ops.common.incidents import IncidentRepo, marker
from ops.common.policy import Policy
from ops.console.bridge import Upstream
from ops.console.call import run
from ops.events import queue
from ops.events.model import SERVER_CONTAINERS, SERVER_MONITORING, TYPES, NewEvent
from ops.events.queue import PublishRefused, enqueue
from ops.servers.containers.config import ConfigError, load_settings
from ops.servers.containers.server import build_server
from ops.servers.containers.service import ContainersService
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import POLICY_FILE, Clock, running_app, write_identities
from ops.tests.test_containers import (
    BROKEN,
    REPO,
    URL,
    A,
    B,
    FakeDocker,
    FakeGitHub,
    FakeRegistry,
    FakeWeb,
    settings_for,
)
from ops.tests.test_monitoring_server import BOT, INCIDENTS, NOW, FakeIncidentRepo

ALERTS = ["StagingBackendDown", "StagingNotReady"]


@needs_store
class IncidentPowerTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = Path(self._tmp.name)
        self.keys = write_identities(
            tmp,
            [
                "incident-agent-staging",
                "deployment-agent-staging",
                "monitoring-agent-staging",
                "operator-console",
            ],
        )
        self.policy = Policy.from_file(POLICY_FILE)
        self.settings = settings_for(tmp, self.store_settings)
        self.docker = FakeDocker()
        self.web = FakeWeb(self.docker)
        self.github = FakeGitHub()
        self.clock = Clock(NOW)
        self.incidents = FakeIncidentRepo(self.clock)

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
            registry=FakeRegistry(),  # type: ignore[arg-type]
            store=self.store,
            policy=lambda: self.policy,
            http=httpx2.AsyncClient(transport=httpx2.MockTransport(self.web)),
            sleep=no_sleep,
            poll_s=3,
            incidents=IncidentRepo(
                GitHubClient(
                    INCIDENTS,
                    StaticTokenAuth("test-token"),
                    http=httpx2.AsyncClient(
                        transport=httpx2.MockTransport(self.incidents)
                    ),
                ),
                bot_login=BOT,
            ),
            clock=self.clock,
        )
        self.audit = AuditLog(tmp / "audit", "containers")
        self.server = build_server(
            self.service,
            verifier=KeyVerifier(load_identities(tmp / "identities.json")),
            audit=self.audit,
            policy=lambda: self.policy,
            guard=WriteGuard(self.store, "containers", lambda: self.policy),
        )

    async def asyncTearDown(self) -> None:
        await self.service.wait_idle()
        self.audit.close()
        await super().asyncTearDown()

    # ---- helpers ------------------------------------------------------------------

    async def call(self, who: str, tool: str, **arguments: Any) -> tuple[int, Any]:
        async with running_app(self.server) as app:
            return await run(
                URL,
                self.keys[who],
                "call",
                tool,
                arguments,
                transport=httpx2.ASGITransport(app=app),
            )

    async def deployed(
        self, sha: str, kind: str = "deploy", previous: str | None = None
    ) -> None:
        found = await deployments.start(
            self.store,
            kind=kind,
            sha=sha,
            previous_sha=previous,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )
        assert found is not None
        await deployments.finish(self.store, found, "succeeded", None)
        self.docker.add_service("backend", sha, found)
        self.docker.add_service("frontend", sha, found)
        self.docker.borrowers = 8

    def incident(self, *, state: str = "open", login: str = BOT) -> int:
        """An incident the monitoring server opened (or not, with another login)."""
        number = self.incidents.add_issue(
            marker(ALERTS, "critical", "monitoring-agent-staging")
            + "\n\nStaging is down.",
            login=login,
            state=state,
        )
        self.clock.now += 60  # past the server's 30-second cache
        return number

    async def restart(self, incident: int, service: str = "backend") -> tuple[int, Any]:
        return await self.call(
            "incident-agent-staging",
            "restart_service",
            service=service,
            incident=incident,
            reason="StagingBackendDown: the container exited",
        )

    def audit_lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.audit.path.read_text().splitlines()]

    # ---- restarts ---------------------------------------------------------------------

    async def test_a_restart_needs_an_open_incident_the_monitoring_server_opened(
        self,
    ) -> None:
        await self.deployed(A)
        code, refused = await self.restart(1)
        self.assertEqual(code, 1)
        self.assertEqual(refused["error"]["code"], "PERMISSION_DENIED")
        self.assertIn("condition not met: incident_open", refused["error"]["message"])
        line = self.audit_lines()[-1]
        self.assertEqual(
            (line["target"], line["outcome"]), ("restart_service", "refused")
        )

        # An issue anyone else opened, even with the marker, is no incident (T2).
        forged = self.incident(login="cmalili")
        _, still = await self.restart(forged)
        self.assertEqual(still["error"]["code"], "PERMISSION_DENIED")

        real = self.incident()
        _, wrong = await self.restart(
            forged
        )  # the condition holds; this number doesn't
        self.assertEqual(wrong["error"]["code"], "NOT_FOUND")

        self.docker.containers["lmops-staging-backend"]["State"] = {"Status": "exited"}
        code, started = await self.restart(real)
        self.assertEqual(code, 0, started)
        self.assertEqual(started["restarts_left"], 1)
        await self.service.wait_idle()
        done = await deployments.get(self.store, started["deployment_id"])
        assert done is not None
        self.assertEqual(
            (done.kind, done.status, done.incident, done.service, done.sha),
            ("restart", "succeeded", real, "backend", A),
        )
        self.assertEqual([s["name"] for s in done.steps], ["restart", "ready"])
        self.assertEqual(self.docker.sha("backend"), A)  # running again
        # A restart never changes what staging should run.
        self.assertEqual((await deployments.current(self.store)).sha, A)  # type: ignore[union-attr]
        _, status = await self.call(
            "incident-agent-staging",
            "get_deployment_status",
            deployment_id=started["deployment_id"],
        )
        self.assertEqual(
            status["deployments"][0]["summary"],
            f"Restart #{done.id} of backend (incident #{real}): back and ready, at "
            f"{A[:12]}.",
        )

    async def test_a_resolved_incident_allows_nothing(self) -> None:
        await self.deployed(A)
        self.incident()  # keeps the condition true
        closed = self.incident(state="closed")
        _, refused = await self.restart(closed)
        self.assertEqual(refused["error"]["code"], "CONFLICT")
        self.assertIn(f"Incident #{closed} is resolved", refused["error"]["message"])

    async def test_only_the_incident_agent_restarts(self) -> None:
        await self.deployed(A)
        number = self.incident()
        for who in (
            "monitoring-agent-staging",
            "operator-console",
            "deployment-agent-staging",
        ):
            _, refused = await self.call(
                who, "restart_service", service="backend", incident=number, reason="no"
            )
            self.assertEqual(refused["error"]["code"], "PERMISSION_DENIED", who)

    async def test_restarts_are_capped_per_incident_and_wait_for_deploys(self) -> None:
        await self.deployed(A)
        number = self.incident()
        for left in (1, 0):
            code, started = await self.restart(number)
            self.assertEqual((code, started["restarts_left"]), (0, left), started)
            await self.service.wait_idle()
        _, capped = await self.restart(number)
        self.assertEqual(capped["error"]["code"], "CONFLICT")
        self.assertIn(
            "backend was restarted 2 time(s) during incident #1, the most one incident "
            "allows (2)",
            capped["error"]["message"],
        )
        self.assertIn("request_rollback", capped["error"]["remediation"])
        # The frontend has its own count.
        code, _ = await self.restart(number, "frontend")
        self.assertEqual(code, 0)
        await self.service.wait_idle()

        # One at a time with deploys (T16), both ways.
        running = await deployments.start(
            self.store,
            kind="deploy",
            sha=B,
            previous_sha=A,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )
        _, busy = await self.restart(number, "frontend")
        self.assertEqual(busy["error"]["code"], "CONFLICT")
        self.assertIn(f"Deploy #{running} is running", busy["error"]["message"])
        await deployments.finish(self.store, running, "failed", "test")  # type: ignore[arg-type]

        # A running restart is a running deployment for the deploy lock.
        holding = await deployments.start(
            self.store,
            kind="restart",
            sha=A,
            previous_sha=A,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
            incident=number,
            service="frontend",
        )
        plan = await self.service.plan(B, "deploy")
        self.assertIn(f"deployment #{holding} is running", plan.blockers)
        await deployments.finish(self.store, holding, "succeeded", None)  # type: ignore[arg-type]

    async def test_a_restart_that_doesnt_help_is_recorded_as_failed(self) -> None:
        await self.deployed(A)
        number = self.incident()
        self.docker.containers.pop("lmops-staging-backend")
        code, started = await self.restart(number)
        self.assertEqual(code, 0)
        await self.service.wait_idle()
        done = await deployments.get(self.store, started["deployment_id"])
        assert done is not None
        self.assertEqual(done.status, "failed")
        self.assertIn(
            "doesn't exist: a deploy or a rollback recreates it", done.error or ""
        )
        # A failed restart still counts.
        self.assertEqual(
            await deployments.restarts(self.store, incident=number, service="backend"),
            1,
        )

    # ---- deploys during an incident ---------------------------------------------------

    async def test_deploys_wait_while_an_incident_is_open_and_rollbacks_dont(
        self,
    ) -> None:
        await self.deployed(A)
        await self.deployed(B, previous=A)
        number = self.incident()
        plan = await self.service.plan(BROKEN, "deploy")
        self.assertIn(
            f"incident #{number} is open: deploys wait until it's resolved (a rollback "
            "may go ahead)",
            plan.blockers,
        )
        rollback = await self.service.plan(A, "rollback")
        self.assertFalse([b for b in rollback.blockers if "incident" in b])

        self.incidents.issues[number]["state"] = "closed"
        self.clock.now += 60
        self.assertFalse((await self.service.plan(BROKEN, "deploy")).blockers)

        self.incidents.down = True
        self.clock.now += 60
        blocked = (await self.service.plan(BROKEN, "deploy")).blockers
        self.assertEqual(len(blocked), 1)
        self.assertTrue(blocked[0].startswith("can't tell whether an incident is open"))

    # ---- rollback requests ------------------------------------------------------------

    async def test_a_rollback_request_names_the_last_good_commit(self) -> None:
        await self.deployed(A)
        await self.deployed(B, previous=A)
        number = self.incident()
        code, asked = await self.call(
            "incident-agent-staging",
            "request_rollback",
            incident=number,
            reason="5xx since the last deploy",
        )
        self.assertEqual(code, 0, asked)
        self.assertEqual(
            (asked["sha"], asked["current_sha"], asked["duplicate"]), (A, B, False)
        )
        (event,) = [
            e for e in await queue.recent(self.store) if e.type == "rollback_requested"
        ]
        self.assertEqual(event.key, f"rollback:{number}:{A}")
        self.assertEqual(event.source, SERVER_CONTAINERS)
        self.assertEqual(
            {
                k: event.payload[k]
                for k in ("incident", "sha", "current_sha", "requested_by")
            },
            {
                "incident": number,
                "sha": A,
                "current_sha": B,
                "requested_by": "incident-agent-staging",
            },
        )
        _, again = await self.call(
            "incident-agent-staging",
            "request_rollback",
            incident=number,
            reason="again",
        )
        self.assertTrue(again["duplicate"])

    async def test_a_commit_rolled_back_from_is_never_the_target(self) -> None:
        await self.deployed(A)
        await self.deployed(B, previous=A)
        await self.deployed(A, kind="rollback", previous=B)  # B was bad
        await self.deployed(BROKEN, previous=A)
        self.assertEqual(await deployments.rollback_target(self.store), (BROKEN, A))

    async def test_nothing_to_roll_back_to(self) -> None:
        await self.deployed(A)
        number = self.incident()
        _, refused = await self.call(
            "incident-agent-staging", "request_rollback", incident=number, reason="5xx"
        )
        self.assertEqual(refused["error"]["code"], "CONFLICT")
        self.assertIn("No earlier successful deployment", refused["error"]["message"])

    # ---- runbooks ---------------------------------------------------------------------

    async def test_runbooks_are_resources_and_prompts(self) -> None:
        async with running_app(self.server) as app:
            transport = httpx2.ASGITransport(app=app)
            async with Upstream(
                URL, self.keys["incident-agent-staging"], transport=transport
            ).client() as client:
                resources = {
                    str(r.uri) for r in (await client.list_resources()).resources
                }
                prompts = {p.name for p in (await client.list_prompts()).prompts}
                tools = {t.name for t in (await client.list_tools()).tools}
                page = (
                    (await client.read_resource("containers://runbooks/staging-down"))
                    .contents[0]
                    .text
                )
                prompt = await client.get_prompt(
                    "runbook-database-down", {"incident": "4"}
                )
        self.assertEqual(
            resources,
            {
                "containers://runbooks/staging-down",
                "containers://runbooks/database-down",
                "containers://runbooks/high-error-rate",
            },
        )
        self.assertEqual(
            prompts,
            {
                "runbook-staging-down",
                "runbook-database-down",
                "runbook-high-error-rate",
            },
        )
        # Listed: the condition applies when it's called.
        self.assertLessEqual({"restart_service", "request_rollback"}, tools)
        self.assertTrue(
            page.startswith("> Source: docs/ops/runbooks/staging-down.md on master")
        )
        self.assertIn("# Runbook: staging is down", page)
        text = prompt.messages[0].content.text
        self.assertTrue(text.startswith("Work incident #4 with this runbook."))
        self.assertIn("# Runbook: staging's database is down", text)


@needs_store
class IncidentEventTests(StoreTestCase):
    async def test_only_their_servers_publish_the_new_events(self) -> None:
        # Item 13b gives them their agents.
        self.assertEqual(TYPES["incident_updated"].handler, "incident-agent")
        self.assertEqual(TYPES["rollback_requested"].handler, "deployment-agent")
        for event_type, wrong in (
            ("rollback_requested", SERVER_MONITORING),
            ("incident_updated", SERVER_CONTAINERS),
        ):
            with self.assertRaises(PublishRefused):
                await enqueue(self.store, NewEvent(event_type, "k:1", wrong))


class IncidentSettingsTests(unittest.TestCase):
    def test_the_incidents_repository_and_the_restart_limit(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        secrets = tmp / "secrets"
        secrets.mkdir(mode=0o700)
        for name in (
            "staging-db.password",
            "staging-auth.secret",
            "staging-smoke.password",
        ):
            (secrets / name).write_text("x" * 24)
            (secrets / name).chmod(0o600)
        key = tmp / "app.pem"
        key.write_text("not a real key")
        key.chmod(0o600)
        write_identities(tmp, ["incident-agent-staging"])
        env = {
            "LM_OPS_CONTAINERS_APP_ID": "123",
            "LM_OPS_CONTAINERS_APP_KEY_FILE": str(key),
            "LM_OPS_IDENTITIES_FILE": str(tmp / "identities.json"),
            "LM_OPS_CONTAINERS_SECRETS_DIR": str(secrets),
            "LM_OPS_CONTAINERS_DOCKER_HOST": "unix:///run/user/1000/docker.sock",
        }
        found = load_settings(env)
        self.assertEqual(
            (found.incidents_repo, found.incident_bot, found.restarts_per_incident),
            ("cmalili/loan-manager-incidents", "lm-ops-monitoring[bot]", 2),
        )
        with self.assertRaises(ConfigError) as caught:
            load_settings(
                {
                    **env,
                    "LM_OPS_CONTAINERS_INCIDENTS_REPO": "cmalili/loan-manager",
                    "LM_OPS_CONTAINERS_RESTARTS_PER_INCIDENT": "9",
                    "LM_OPS_MONITORING_APP_SLUG": "Not A Slug",
                }
            )
        text = str(caught.exception)
        self.assertIn("must be the private incidents repository", text)
        self.assertIn(
            "LM_OPS_CONTAINERS_RESTARTS_PER_INCIDENT must be a whole number from 1 to 5",
            text,
        )
        self.assertIn("LM_OPS_MONITORING_APP_SLUG must be an App slug", text)
