"""Item 7: the ops store, the freeze switch and the hourly write budgets.

The guard runs before every write on every server: the freeze switch first,
then the caller's role budget and the cap for everyone (ops/policy.yaml
`limits`). It fails closed when the store can't be used.
"""

import json
import shutil
import tempfile
from pathlib import Path

import httpx2

from ops.common.audit import AuditLog, SecurityMonitor
from ops.common.auth import KeyVerifier, load_identities
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.common.reloading import ReloadingFile
from ops.common.store import LATEST, Store, StoreSettings
from ops.console.call import run
from ops.servers.cicd.server import build_server
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import (
    FAILED_RUN,
    POLICY_FILE,
    FakeGitHub,
    make_service,
    running_app,
    write_identities,
)

URL = "http://127.0.0.1:18101/mcp"


def small_policy(incident: int = 2, everyone: int = 3) -> Policy:
    text = POLICY_FILE.read_text()
    text = text.replace(
        "limits:\n  writes_per_hour: 50", f"limits:\n  writes_per_hour: {everyone}"
    )
    text = text.replace(
        "limits: { writes_per_hour: 10 }", f"limits: {{ writes_per_hour: {incident} }}"
    )
    return Policy.from_text(text)


@needs_store
class StoreTests(StoreTestCase):
    async def test_schema_is_versioned_and_init_is_repeatable(self) -> None:
        self.assertEqual(await self.store.schema_version(), LATEST)
        self.assertEqual(await self.store.init(), [])
        await self.store.require_schema()

    async def test_the_freeze_switch_keeps_a_history(self) -> None:
        self.assertFalse((await self.store.freeze_state()).frozen)
        await self.store.set_freeze(True, "deploy in progress", "christopher")
        state = await self.store.freeze_state()
        self.assertEqual((state.frozen, state.changed_by), (True, "christopher"))
        await self.store.set_freeze(False, "done", "christopher")
        history = await self.store.freeze_history()
        self.assertEqual([h["frozen"] for h in history], [False, True])


@needs_store
class GuardTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.policy = small_policy(incident=2, everyone=3)
        self.guard = WriteGuard(self.store, "cicd", lambda: self.policy)

    async def test_role_budget_then_the_cap_for_everyone(self) -> None:
        incident, deployer = "incident-agent-staging", "deployment-agent-staging"
        self.assertIsNone(await self.guard.check(incident, "rerun_failed_jobs"))
        self.assertIsNone(await self.guard.check(incident, "escalate_failure"))
        over = await self.guard.check(incident, "cancel_pipeline")
        self.assertEqual(over.code.value, "BUDGET_EXHAUSTED")
        self.assertEqual(over.context["scope"], "identity")
        self.assertGreater(over.retry_after_s, 3000)  # the oldest write leaves in ~1 h
        self.assertFalse(over.retry_safe)
        self.assertIsNone(await self.guard.check(deployer, "trigger_pipeline"))
        capped = await self.guard.check(deployer, "trigger_pipeline")
        self.assertEqual(capped.context["scope"], "all")
        async with self.store.transaction() as cur:
            await cur.execute("SELECT identity, tool FROM writes ORDER BY id")
            rows = [(r["identity"], r["tool"]) for r in await cur.fetchall()]
        # Refused writes aren't counted.
        self.assertEqual(
            rows,
            [
                (incident, "rerun_failed_jobs"),
                (incident, "escalate_failure"),
                (deployer, "trigger_pipeline"),
            ],
        )

    async def test_a_role_without_a_limit_may_not_write(self) -> None:
        refused = await self.guard.check("operator-console", "cancel_pipeline")
        self.assertEqual(refused.code.value, "BUDGET_EXHAUSTED")
        self.assertIn("no write budget", refused.message)
        self.assertIsNone(
            (await self.guard.check("incident-agent-staging", "cancel_pipeline"))
        )

    async def test_the_freeze_comes_first_and_refuses_everyone(self) -> None:
        await self.store.set_freeze(True, "investigating a loop", "christopher")
        refused = await self.guard.check("incident-agent-staging", "rerun_failed_jobs")
        self.assertEqual(refused.code.value, "FROZEN")
        self.assertIn("investigating a loop", refused.message)
        self.assertFalse(await self.guard.freeze_off())
        await self.store.set_freeze(False, "fixed", "christopher")
        self.assertTrue(await self.guard.freeze_off())
        self.assertIsNone(
            await self.guard.check("incident-agent-staging", "rerun_failed_jobs")
        )

    async def test_no_usable_store_means_no_writes(self) -> None:
        for guard in (
            WriteGuard(None, "cicd", lambda: self.policy),
            WriteGuard(
                Store(StoreSettings(password_file=Path("/nonexistent/password"))),
                "cicd",
                lambda: self.policy,
            ),
            WriteGuard(
                Store(
                    StoreSettings(
                        port=1, password_file=self.store_settings.password_file
                    )
                ),
                "cicd",
                lambda: self.policy,
            ),
        ):
            refused = await guard.check("incident-agent-staging", "rerun_failed_jobs")
            self.assertEqual(refused.code.value, "UPSTREAM_UNAVAILABLE")
            self.assertIn("Writes are refused", refused.message)
            self.assertFalse(await guard.freeze_off())


@needs_store
class FreezeThroughTheServerTests(StoreTestCase):
    """The screenshot: a write refused while frozen, and its audit line."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.dir = Path(tempfile.mkdtemp())
        names = ["incident-agent-staging", "operator-console"]
        self.keys = write_identities(self.dir, names)
        policy_path = self.dir / "policy.yaml"
        shutil.copy(POLICY_FILE, policy_path)
        policy_path.chmod(0o644)
        self.policy = ReloadingFile(policy_path, Policy.from_file, label="policy")
        identities = ReloadingFile(
            self.dir / "identities.json", load_identities, label="identities"
        )
        self.audit = AuditLog(self.dir / "audit", "cicd")
        self.fake = FakeGitHub()
        self.service = make_service(self.fake)
        self.server = build_server(
            self.service,
            verifier=KeyVerifier(identities.get),
            audit=self.audit,
            policy=self.policy.get,
            monitor=SecurityMonitor(self.audit, threshold=2),
            guard=WriteGuard(self.store, "cicd", self.policy.get),
        )

    async def asyncTearDown(self) -> None:
        self.audit.close()
        await self.service.github.aclose()
        await super().asyncTearDown()

    async def call(self, app, tool: str, **arguments):
        return await run(
            URL,
            self.keys["incident-agent-staging"],
            "call",
            tool,
            arguments,
            transport=httpx2.ASGITransport(app=app),
        )

    async def test_frozen_writes_never_run_and_are_audited(self) -> None:
        await self.store.set_freeze(True, "demo", "christopher")
        async with running_app(self.server) as app:
            before = len(self.fake.requests)
            code, frozen = await self.call(
                app, "cancel_pipeline", run_id=FAILED_RUN, reason="test"
            )
            code2, again = await self.call(
                app, "cancel_pipeline", run_id=FAILED_RUN, reason="test"
            )
            self.assertEqual(len(self.fake.requests), before)  # the tool never ran
            _, read = await self.call(app, "get_pipeline_status", branch="master")
            await self.store.set_freeze(False, "over", "christopher")
            _, allowed = await self.call(
                app, "cancel_pipeline", run_id=FAILED_RUN, reason="test"
            )
        self.assertEqual((code, frozen["error"]["code"]), (1, "FROZEN"))
        self.assertIn("demo", frozen["error"]["message"])
        self.assertNotIn("error", read)  # reads go on during a freeze
        # It ran this time: the run already finished, so there was nothing to cancel.
        self.assertNotIn("error", allowed)
        self.assertFalse(allowed["performed"])
        lines = [json.loads(x) for x in self.audit.path.read_text().splitlines()]
        refused = [x for x in lines if x.get("error_code") == "FROZEN"]
        self.assertEqual(len(refused), 2)
        self.assertEqual(refused[0]["outcome"], "refused")
        self.assertEqual(refused[0]["identity"], "incident-agent-staging")
        # A freeze refuses everyone: not a misuse alert, however often it happens.
        self.assertFalse([x for x in lines if x.get("event") == "security_alert"])
        async with self.store.transaction() as cur:
            await cur.execute("SELECT identity, tool, correlation_id FROM writes")
            counted = await cur.fetchall()
        self.assertEqual(len(counted), 1)  # only the write that ran
        self.assertTrue(counted[0]["correlation_id"])
        self.assertEqual(code2, 1)
        self.assertEqual(again["error"]["code"], "FROZEN")
