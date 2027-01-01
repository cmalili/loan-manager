"""Item 7: events from GitHub, the queue, the receiver, the poller, the dispatcher."""

import hashlib
import hmac
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx2

from ops.agents.mcp import SessionError
from ops.common.audit import AuditLog
from ops.common.settings import ConfigError
from ops.common.store import Store, StoreSettings
from ops.events import queue
from ops.events.config import load_events_settings
from ops.events.dispatcher import READ_ONLY_TYPES, Dispatcher, handler_env, summarize
from ops.events.model import NewEvent, from_github, pr_event, run_events
from ops.events.poller import poll
from ops.events.receiver import build_app, signature_ok
from ops.tests.store_support import StoreTestCase, needs_store

REPO = "cmalili/loan-manager"
SHA = "a" * 40
SHA2 = "b" * 40
SECRET = b"test-secret-with-enough-characters"


def pr_payload(action: str, *, draft: bool = False, repo: str = REPO, sha: str = SHA):
    return {
        "action": action,
        "repository": {"full_name": repo},
        "pull_request": {
            "number": 11,
            "state": "open",
            "draft": draft,
            "head": {"sha": sha, "repo": {"full_name": repo}},
        },
    }


def run_payload(
    conclusion: str,
    *,
    path=".github/workflows/ci.yml",
    branch="test/x",
    event="pull_request",
    fork=False,
):
    return {
        "action": "completed",
        "repository": {"full_name": REPO},
        "workflow_run": {
            "id": 4242,
            "run_attempt": 1,
            "path": path,
            "event": event,
            "head_branch": branch,
            "head_sha": SHA,
            "conclusion": conclusion,
            "head_repository": {"full_name": "someone/fork" if fork else REPO},
        },
    }


PING_URL = "https://hc-ping.com/0f3a5f3e-1111-4222-8333-444455556666"


class ModelTests(unittest.TestCase):
    def test_pull_request_deliveries(self) -> None:
        opened = from_github("pull_request", pr_payload("opened"), repo=REPO)
        pushed = from_github("pull_request", pr_payload("synchronize"), repo=REPO)
        self.assertEqual(
            [(e.type, e.key) for e in opened], [("pr_opened", f"pr:11:{SHA}")]
        )
        self.assertEqual([e.type for e in pushed], ["pr_updated"])
        self.assertEqual(pushed[0].payload["pr"], 11)
        for ignored in (
            pr_payload("opened", draft=True),
            pr_payload("labeled"),
            pr_payload("opened", repo="someone/else"),
            pr_payload("opened", sha="not-a-sha"),
        ):
            self.assertEqual(from_github("pull_request", ignored, repo=REPO), [])

    def test_workflow_run_deliveries(self) -> None:
        failed = from_github("workflow_run", run_payload("failure"), repo=REPO)
        self.assertEqual(
            [(e.type, e.key) for e in failed], [("run_failed", "run:4242:1")]
        )
        self.assertEqual(failed[0].payload["run_id"], 4242)
        green = from_github(
            "workflow_run",
            run_payload("success", branch="master", event="push"),
            repo=REPO,
        )
        self.assertEqual(
            [(e.type, e.key) for e in green], [("master_green", f"master:{SHA}")]
        )
        for ignored in (
            run_payload("failure", path=".github/workflows/pr-flags.yml"),
            run_payload("failure", fork=True),
            run_payload("success"),  # a green branch isn't news
            run_payload("cancelled"),
        ):
            self.assertEqual(from_github("workflow_run", ignored, repo=REPO), [])
        self.assertEqual(
            from_github("issues", {"repository": {"full_name": REPO}}, repo=REPO), []
        )

    def test_approval_runs_become_approval_decided_never_run_failed(self) -> None:
        deploy = f"Approval apr-0123456789ab: deploy commit:{SHA} @ {SHA}"

        def approval(conclusion: str, **changes) -> dict:
            payload = run_payload(
                conclusion,
                path=".github/workflows/approval.yml",
                branch="master",
                event="workflow_dispatch",
            )
            payload["workflow_run"]["display_title"] = deploy
            payload["workflow_run"].update(changes)
            return payload

        approved = from_github("workflow_run", approval("success"), repo=REPO)
        rejected = from_github("workflow_run", approval("failure"), repo=REPO)
        self.assertEqual(
            [(e.type, e.key) for e in approved + rejected],
            [("approval_decided", "approval:4242")] * 2,
        )
        self.assertEqual(
            approved[0].payload,
            {
                "run_id": 4242,
                "request_id": "apr-0123456789ab",
                "action": "deploy",
                "target": f"commit:{SHA}",
                "fingerprint": SHA,
                "conclusion": "success",
                "sha": SHA,
            },
        )
        merge = from_github(
            "workflow_run",
            approval(
                "success",
                display_title=f"Approval apr-0123456789ab: merge pr:11 @ {SHA}",
            ),
            repo=REPO,
        )
        self.assertNotIn("sha", merge[0].payload)  # nothing for the deployment agent
        # The poller sees the same run through list_workflow_runs.
        polled = run_events(
            {
                "id": 4242,
                "attempt": 1,
                "workflow_file": ".github/workflows/approval.yml@refs/heads/master",
                "event": "workflow_dispatch",
                "branch": "master",
                "head_sha": SHA2,
                "conclusion": "success",
                "title": deploy,
                "from_fork": False,
            },
            source="poller",
            workflows=(".github/workflows/ci.yml",),
            default_branch="master",
        )
        self.assertEqual([e.key for e in polled], ["approval:4242"])
        for ignored in (
            approval("success", display_title="Approval: deploy everything"),
            approval(
                "success",
                display_title=f"Approval apr-0123456789ab: deploy commit:{SHA} @ {SHA2}"
                + "x",
            ),
            approval("success", head_branch="test/x"),
            approval("success", event="push"),
            approval(None),
        ):
            self.assertEqual(from_github("workflow_run", ignored, repo=REPO), [])

    def test_correlation_ids_fit_the_servers_pattern(self) -> None:
        from ops.agents.mcp import VALID_CORRELATION_ID

        cid = pr_event(11, SHA, opened=False, source="poller").correlation_id()
        self.assertRegex(cid, VALID_CORRELATION_ID)
        self.assertTrue(cid.startswith("ev-pr-updated-"))

    def test_signature_check(self) -> None:
        body = b'{"zen": "Keep it logically awesome."}'
        good = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
        self.assertTrue(signature_ok(SECRET, body, good))
        self.assertFalse(signature_ok(SECRET, body + b" ", good))
        self.assertFalse(signature_ok(SECRET, body, None))
        self.assertFalse(signature_ok(SECRET, body, "sha1=" + good[7:]))


@needs_store
class QueueTests(StoreTestCase):
    async def test_duplicates_are_dropped_and_counted(self) -> None:
        first = pr_event(11, SHA, opened=True, source="webhook")
        again = pr_event(
            11, SHA, opened=False, source="poller"
        )  # same commit, other source
        event_id, new = await queue.enqueue(self.store, first)
        same_id, new_again = await queue.enqueue(self.store, again)
        self.assertEqual((same_id, new, new_again), (event_id, True, False))
        (event,) = await queue.recent(self.store)
        self.assertEqual((event.duplicates, event.handler), (1, "review-agent"))
        self.assertEqual(
            await queue.seen(self.store, first.key, "pr:12:x"), {first.key}
        )
        self.assertEqual(await queue.known_prs(self.store, 11, 12), {11})

    async def test_only_allowed_sources_publish(self) -> None:
        with self.assertRaises(queue.PublishRefused):
            await queue.enqueue(self.store, NewEvent("run_failed", "run:1:1", "timer"))
        with self.assertRaises(queue.PublishRefused):
            await queue.enqueue(
                self.store,
                NewEvent("master_green", "master:x", "agent:incident-agent-staging"),
            )
        with self.assertRaises(queue.PublishRefused):
            await queue.enqueue(self.store, NewEvent("deploy_now", "x", "webhook"))

    async def test_priority_then_age_then_retries_and_parking(self) -> None:
        await queue.enqueue(
            self.store, NewEvent("poll_github", "timer:poll_github:1", "timer")
        )
        await queue.enqueue(
            self.store, pr_event(11, SHA, opened=True, source="webhook")
        )
        await queue.enqueue(
            self.store, NewEvent("run_failed", "run:5:1", "poller", {"run_id": 5})
        )
        order = []
        while event := await queue.claim(self.store):
            order.append(event.type)
            await queue.finish(self.store, event.id, "done", "ok")
        self.assertEqual(order, ["run_failed", "pr_opened", "poll_github"])

        event_id, _ = await queue.enqueue(
            self.store, NewEvent("run_failed", "run:6:1", "poller", {"run_id": 6})
        )
        statuses = []
        for _ in range(3):
            async with self.store.transaction() as cur:  # skip the backoff wait
                await cur.execute(
                    "UPDATE events SET available_at = now() WHERE id = %s", (event_id,)
                )
            event = await queue.claim(self.store)
            statuses.append(await queue.fail(self.store, event.id, "boom"))
        self.assertEqual(statuses, ["queued", "queued", "parked"])
        (parked,) = await queue.recent(self.store, status="parked")
        self.assertEqual((parked.attempts, parked.outcome), (3, "boom"))
        self.assertTrue(await queue.requeue(self.store, event_id))
        self.assertFalse(await queue.requeue(self.store, event_id))  # not parked now

    async def test_release_and_recover(self) -> None:
        event_id, _ = await queue.enqueue(
            self.store, NewEvent("run_failed", "run:7:1", "poller", {"run_id": 7})
        )
        event = await queue.claim(self.store)
        await queue.release(self.store, event.id, "frozen")
        (back,) = await queue.recent(self.store)
        self.assertEqual((back.status, back.attempts), ("queued", 0))
        await queue.claim(self.store)
        self.assertEqual(await queue.recover(self.store), [event_id])
        (retry,) = await queue.recent(self.store)
        self.assertEqual((retry.status, retry.attempts), ("queued", 1))

    async def test_a_frozen_claim_takes_only_read_only_types(self) -> None:
        await queue.enqueue(
            self.store, pr_event(11, SHA, opened=True, source="webhook")
        )
        self.assertIsNone(await queue.claim(self.store, types=READ_ONLY_TYPES))
        await queue.enqueue(
            self.store, NewEvent("poll_github", "timer:poll_github:9", "timer")
        )
        event = await queue.claim(self.store, types=READ_ONLY_TYPES)
        self.assertEqual(event.type, "poll_github")

    async def test_the_log_can_hide_polls_that_queued_nothing(self) -> None:
        outcomes = {
            1: "checked 3 run(s) and 1 PR(s); queued 0 event(s)",
            2: "checked 3 run(s) and 1 PR(s); queued 1 event(s): #9 run_failed",
            3: "checked 0 run(s) and 0 PR(s); queued 0 event(s); errors: cicd down",
            4: "first poll: cursor set to now, nothing replayed",
        }
        for slot, outcome in outcomes.items():
            event_id, _ = await queue.enqueue(
                self.store,
                NewEvent("poll_github", f"timer:poll_github:{slot}", "timer"),
            )
            await queue.finish(self.store, event_id, "done", outcome)
        await queue.enqueue(
            self.store, NewEvent("run_failed", "run:7:1", "poller", {"run_id": 7})
        )
        everything = await queue.recent(self.store)
        shown = await queue.recent(self.store, hide_quiet_polls=True)
        self.assertEqual(len(everything), 5)
        self.assertEqual(
            [e.outcome for e in shown if e.type == "poll_github"],
            [outcomes[4], outcomes[3], outcomes[2]],
        )
        self.assertEqual(shown[0].type, "run_failed")
        queued = await queue.recent(self.store, status="queued", hide_quiet_polls=True)
        self.assertEqual([e.type for e in queued], ["run_failed"])


def settings(directory: Path, **env: str):
    return load_events_settings(
        {
            "LM_OPS_EVENTS_SECRET_FILE": str(directory / "webhook.secret"),
            "LM_OPS_AUDIT_DIR": str(directory / "audit"),
            **env,
        }
    )


@needs_store
class ReceiverTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.dir = Path(tempfile.mkdtemp())
        self.settings = settings(self.dir)
        self.audit = AuditLog(self.dir / "audit", "events-receiver")
        self.app = build_app(self.settings, SECRET, self.store, self.audit)

    async def asyncTearDown(self) -> None:
        self.audit.close()
        await super().asyncTearDown()

    async def post(
        self,
        event: str,
        payload,
        *,
        secret=SECRET,
        delivery="d-1",
        app=None,
        content_type="application/json",
    ):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app or self.app),
            base_url="http://127.0.0.1:18110",
        ) as client:
            return await client.post(
                "/github",
                content=body,
                headers={
                    "content-type": content_type,
                    "x-github-event": event,
                    "x-github-delivery": delivery,
                    "x-hub-signature-256": signature,
                },
            )

    def audit_lines(self):
        return [json.loads(x) for x in self.audit.path.read_text().splitlines()]

    async def test_signed_deliveries_become_events_once(self) -> None:
        first = await self.post("workflow_run", run_payload("failure"))
        again = await self.post("workflow_run", run_payload("failure"), delivery="d-2")
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json()["events"][0]["type"], "run_failed")
        self.assertEqual(
            (first.json()["events"][0]["new"], again.json()["events"][0]["new"]),
            (True, False),
        )
        pong = await self.post("ping", {"zen": "hi"})
        self.assertEqual(pong.json(), {"ok": True, "pong": True})
        accepted = [x for x in self.audit_lines() if x["event"] == "webhook_accepted"]
        self.assertEqual(len(accepted), 2)

    async def test_forged_or_odd_deliveries_are_refused(self) -> None:
        forged = await self.post(
            "workflow_run",
            run_payload("success", branch="master", event="push"),
            secret=b"guessed",
        )
        self.assertEqual(forged.status_code, 401)
        self.assertEqual(
            await queue.recent(self.store), []
        )  # no fake "master is green"
        wrong_type = await self.post(
            "pull_request",
            pr_payload("opened"),
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(wrong_type.status_code, 415)
        with mock.patch("ops.events.receiver.MAX_BODY", 10):
            big = await self.post("pull_request", pr_payload("opened"))
        self.assertEqual(big.status_code, 413)
        reasons = [
            x["reason"] for x in self.audit_lines() if x["event"] == "webhook_rejected"
        ]
        self.assertEqual(
            reasons,
            ["bad or missing signature", "expected application/json", "body over 5 MB"],
        )

    async def test_store_down_is_a_failed_delivery(self) -> None:
        down = Store(
            StoreSettings(port=1, password_file=self.store_settings.password_file)
        )
        app = build_app(self.settings, SECRET, down, self.audit)
        response = await self.post("pull_request", pr_payload("opened"), app=app)
        self.assertEqual(response.status_code, 503)


@needs_store
class PollerTests(StoreTestCase):
    def run_item(self, run_id: int, conclusion: str, updated: str, **extra):
        return {
            "id": run_id,
            "attempt": 1,
            "workflow_file": ".github/workflows/ci.yml",
            "event": "pull_request",
            "branch": "test/x",
            "commit_sha": SHA,
            "conclusion": conclusion,
            "updated_at": updated,
            "from_fork": False,
            **extra,
        }

    async def poll(self, runs, prs):
        async def list_runs():
            if isinstance(runs, Exception):
                raise runs
            return runs

        async def list_prs():
            return prs

        return await poll(
            self.store,
            list_runs=list_runs,
            list_prs=list_prs,
            workflows=(".github/workflows/ci.yml",),
            default_branch="master",
            cid="ev-poll-github-test1234",
        )

    async def test_first_poll_replays_nothing_then_new_activity_is_queued(self) -> None:
        old_run = self.run_item(1, "failure", "2026-01-01T00:00:00Z")
        first = await self.poll([old_run], [])
        self.assertTrue(first.started_from_now)
        self.assertEqual(await queue.recent(self.store), [])
        async with (
            self.store.transaction() as cur
        ):  # pretend the first poll was long ago
            await cur.execute(
                "UPDATE cursors SET value = %s",
                (
                    json.dumps(
                        {
                            "runs_after": "2026-06-01T00:00:00Z",
                            "prs_after": "2026-06-01T00:00:00Z",
                        }
                    ),
                ),
            )
        runs = [
            old_run,
            self.run_item(2, "failure", "2026-12-13T10:00:00Z"),
            self.run_item(3, "success", "2026-12-13T10:01:00Z"),
            self.run_item(4, "failure", "2026-12-13T10:02:00Z", from_fork=True),
        ]
        prs = [
            {
                "number": 11,
                "head_sha": SHA,
                "draft": False,
                "updated_at": "2026-12-13T10:03:00Z",
                "from_fork": False,
            },
            {
                "number": 12,
                "head_sha": SHA2,
                "draft": True,
                "updated_at": "2026-12-13T10:04:00Z",
            },
        ]
        report = await self.poll(runs, prs)
        self.assertEqual(
            [e["type"] for e in report.events], ["run_failed", "pr_opened"]
        )
        again = await self.poll(runs, prs)  # nothing new since
        self.assertEqual(again.events, [])
        cursor = await queue.get_cursor(self.store, "github")
        self.assertEqual(
            cursor,
            {"runs_after": "2026-12-13T10:02:00Z", "prs_after": "2026-12-13T10:03:00Z"},
        )

    async def test_a_webhook_already_queued_it_and_one_side_failing(self) -> None:
        await self.poll([], [])
        async with self.store.transaction() as cur:
            await cur.execute(
                "UPDATE cursors SET value = %s",
                (
                    json.dumps(
                        {
                            "runs_after": "2026-06-01T00:00:00Z",
                            "prs_after": "2026-06-01T00:00:00Z",
                        }
                    ),
                ),
            )
        await queue.enqueue(
            self.store, pr_event(11, SHA, opened=True, source="webhook")
        )
        prs = [
            {
                "number": 11,
                "head_sha": SHA,
                "draft": False,
                "updated_at": "2026-12-13T10:03:00Z",
            }
        ]
        report = await self.poll(
            SessionError("SERVER_DOWN", "cicd is down", "start it"), prs
        )
        self.assertEqual(report.events, [])  # the webhook's event stands
        self.assertEqual(report.errors, ["runs: cicd is down"])
        cursor = await queue.get_cursor(self.store, "github")
        self.assertEqual(
            cursor["runs_after"], "2026-06-01T00:00:00Z"
        )  # runs retried next time


class FakeDispatcher(Dispatcher):
    """Runs a small Python script instead of an agent; records the command."""

    script = 'print(\'{"decision": "review", "actions": [{"tool": "post_review_comment", "ok": true}]}\')'
    commands: list

    def command(self, event):
        real = super().command(event)
        if isinstance(real, str):
            return real
        self.commands.append(real)
        return [sys.executable, "-c", self.script]


@needs_store
class DispatcherTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.dir = Path(tempfile.mkdtemp())
        for name in ("review.env", "incident.env", "poller.env"):
            (self.dir / name).write_text("LM_OPS_AGENT_IDENTITY=x\n")
        self.settings = settings(
            self.dir,
            LM_OPS_EVENTS_REVIEW_AGENT_ENV=str(self.dir / "review.env"),
            LM_OPS_EVENTS_INCIDENT_AGENT_ENV=str(self.dir / "incident.env"),
            LM_OPS_EVENTS_POLLER_ENV=str(self.dir / "poller.env"),
        )
        self.audit = AuditLog(self.dir / "audit", "events-dispatcher")
        self.now = 1_000_000.0
        self.dispatcher = FakeDispatcher(
            self.settings, self.store, self.audit, clock=lambda: self.now
        )
        self.dispatcher.commands = []

    async def asyncTearDown(self) -> None:
        self.audit.close()
        await super().asyncTearDown()

    async def test_routes_each_event_to_its_agent_with_its_correlation_id(self) -> None:
        await queue.enqueue(
            self.store, pr_event(11, SHA, opened=True, source="webhook")
        )
        await queue.enqueue(
            self.store, NewEvent("run_failed", "run:5:1", "webhook", {"run_id": 5})
        )
        while await self.dispatcher.step():
            pass
        events = {e.type: e for e in await queue.recent(self.store)}
        self.assertEqual(events["pr_opened"].status, "done")
        self.assertEqual(events["pr_opened"].outcome, "review; post_review_comment ok")
        incident, review = self.dispatcher.commands[0], self.dispatcher.commands[1]
        self.assertEqual(incident[1:3], ["-m", "ops.agents.incident"])
        self.assertIn("--run-id", incident)
        self.assertEqual(review[review.index("--pr") + 1], "11")
        self.assertEqual(
            review[review.index("--correlation-id") + 1],
            events["pr_opened"].correlation_id,
        )
        self.assertEqual(
            review[review.index("--env-file") + 1], str(self.dir / "review.env")
        )
        # The timer queued one poll for this time slot, and it ran (read-only).
        self.assertEqual(events["poll_github"].status, "done")

    async def test_no_handler_yet_or_handler_off_is_skipped(self) -> None:
        await queue.enqueue(
            self.store,
            NewEvent("master_green", f"master:{SHA}", "webhook", {"run_id": 1}),
        )
        off = FakeDispatcher(
            settings(self.dir), self.store, self.audit
        )  # no env files: all off
        off.commands = []
        await queue.enqueue(
            self.store, pr_event(12, SHA, opened=True, source="webhook")
        )
        while await off.step():
            pass
        outcomes = {
            e.type: (e.status, e.outcome) for e in await queue.recent(self.store)
        }
        self.assertEqual(outcomes["master_green"][0], "skipped")
        self.assertIn(
            "LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV not set", outcomes["master_green"][1]
        )
        self.assertIn(
            "LM_OPS_EVENTS_REVIEW_AGENT_ENV not set", outcomes["pr_opened"][1]
        )
        self.assertNotIn("poll_github", outcomes)  # no poller configured: no timer
        self.assertEqual(off.commands, [])

    async def test_the_metrics_exporter_runs_on_its_own_timer_even_when_frozen(
        self,
    ) -> None:
        """Item 11b: an export_metrics event every 5 minutes, read-only."""
        (self.dir / "exporter.env").write_text("LM_OPS_AGENT_IDENTITY=x\n")
        dispatcher = FakeDispatcher(
            settings(
                self.dir,
                LM_OPS_EVENTS_METRICS_EXPORTER_ENV=str(self.dir / "exporter.env"),
            ),
            self.store,
            self.audit,
            clock=lambda: self.now,
        )
        dispatcher.commands = []
        dispatcher.script = 'print(\'{"summary": "ci.prom: 40 samples"}\')'
        self.assertEqual(dispatcher.settings.export_every_s, 300)
        await self.store.set_freeze(True, "demo", "christopher")
        while await dispatcher.step():
            pass
        self.now += 120  # same 5-minute slot: nothing new
        while await dispatcher.step():
            pass
        self.now += 300
        while await dispatcher.step():
            pass
        await self.store.set_freeze(False, "over", "christopher")
        exports = [
            e for e in await queue.recent(self.store) if e.type == "export_metrics"
        ]
        self.assertEqual([e.status for e in exports], ["done", "done"])
        self.assertEqual(exports[0].outcome, "ci.prom: 40 samples")
        command = dispatcher.commands[0]
        self.assertEqual(command[1:3], ["-m", "ops.metrics.exporter"])
        self.assertEqual(
            command[command.index("--env-file") + 1], str(self.dir / "exporter.env")
        )
        # No poller configured: the poll timer stays quiet.
        self.assertFalse(
            [e for e in await queue.recent(self.store) if e.type == "poll_github"]
        )

    async def test_an_event_whose_server_is_down_waits_without_losing_attempts(
        self,
    ) -> None:
        """Item 16a: exit 75. Before, three tries in six minutes parked it."""
        event_id, _ = await queue.enqueue(
            self.store, pr_event(11, SHA, opened=True, source="webhook")
        )
        self.dispatcher.script = (
            "import sys; print('SERVER_UNAVAILABLE: The git server keeps failing',"
            " file=sys.stderr); sys.exit(75)"
        )

        async def try_again() -> queue.Event:
            async with self.store.transaction() as cur:
                await cur.execute("UPDATE events SET available_at = now()")
            while await self.dispatcher.step():
                pass
            return {e.id: e for e in await queue.recent(self.store)}[event_id]

        for _ in range(5):
            event = await try_again()
            self.assertEqual((event.status, event.attempts), ("queued", 0))
            self.assertEqual(
                event.outcome,
                "waiting for a server: SERVER_UNAVAILABLE: The git server keeps failing",
            )
        wait = (event.available_at - event.started_at).total_seconds()
        self.assertAlmostEqual(wait, 30, delta=5)
        # The older the event, the longer the wait, up to 2 minutes.
        async with self.store.transaction() as cur:
            await cur.execute(
                "UPDATE events SET received_at = now() - interval '3 hours'"
            )
        event = await try_again()
        wait = (event.available_at - event.started_at).total_seconds()
        self.assertAlmostEqual(wait, 120, delta=5)
        # The server is back: the event is handled.
        self.dispatcher.script = 'print(\'{"summary": "reviewed"}\')'
        event = await try_again()
        self.assertEqual((event.status, event.outcome), ("done", "reviewed"))

    async def test_after_a_day_a_waiting_event_is_an_ordinary_failure(self) -> None:
        event_id, _ = await queue.enqueue(
            self.store, pr_event(11, SHA, opened=True, source="webhook")
        )
        async with self.store.transaction() as cur:
            await cur.execute(
                "UPDATE events SET received_at = now() - interval '25 hours'"
            )
        statuses = []
        for _ in range(queue.MAX_ATTEMPTS):
            async with self.store.transaction() as cur:
                await cur.execute("UPDATE events SET available_at = now()")
            self.assertIsNotNone(await queue.claim(self.store, types=["pr_opened"]))
            statuses.append(await queue.hold(self.store, event_id, "still down"))
        self.assertEqual(statuses, ["queued", "queued", "parked"])

    async def test_the_log_hides_exports_that_worked(self) -> None:
        for slot, outcome in ((1, "ci.prom: 40 samples"), (2, "failed: CI: down")):
            event_id, _ = await queue.enqueue(
                self.store,
                NewEvent("export_metrics", f"timer:export_metrics:{slot}", "timer"),
            )
            await queue.finish(self.store, event_id, "done", outcome)
        shown = await queue.recent(self.store, hide_quiet_polls=True)
        self.assertEqual([e.outcome for e in shown], ["failed: CI: down"])
        self.assertEqual(len(await queue.recent(self.store)), 2)

    def monitoring_dispatcher(self, pings: list, **env: str) -> FakeDispatcher:
        """Item 12b: the monitoring agent's timer, with a Healthchecks check."""
        (self.dir / "monitoring.env").write_text("LM_OPS_AGENT_IDENTITY=x\n")
        ping = self.dir / "healthchecks.url"
        ping.write_text(f"{PING_URL}\n")
        ping.chmod(0o600)

        def healthchecks(request: httpx2.Request) -> httpx2.Response:
            pings.append((request.method, str(request.url), request.content.decode()))
            return httpx2.Response(200, text="OK")

        dispatcher = FakeDispatcher(
            settings(
                self.dir,
                LM_OPS_EVENTS_MONITORING_AGENT_ENV=str(self.dir / "monitoring.env"),
                LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE=str(ping),
                **env,
            ),
            self.store,
            self.audit,
            clock=lambda: self.now,
            heartbeat_transport=httpx2.MockTransport(healthchecks),
        )
        dispatcher.commands = []
        return dispatcher

    async def test_monitoring_runs_every_5_minutes_and_reports_each_run(
        self,
    ) -> None:
        pings: list = []
        dispatcher = self.monitoring_dispatcher(pings)
        self.assertEqual(dispatcher.settings.monitor_every_s, 300)
        dispatcher.script = 'print(\'{"summary": "nothing new (nothing firing)"}\')'
        while await dispatcher.step():
            pass
        self.now += 120  # same slot: no second run
        while await dispatcher.step():
            pass
        self.now += 300
        dispatcher.script = (
            'import sys; print(\'{"summary": "error: send_alert: UPSTREAM_UNAVAILABLE"}\')'
            "; sys.exit(1)"
        )
        while await dispatcher.step():
            pass
        runs = [
            e for e in await queue.recent(self.store) if e.type == "monitor_staging"
        ]
        self.assertEqual(
            [(e.status, e.outcome) for e in runs],
            [
                ("done", "failed: error: send_alert: UPSTREAM_UNAVAILABLE"),  # no retry
                ("done", "nothing new (nothing firing)"),
            ],
        )
        command = dispatcher.commands[0]
        self.assertEqual(command[1:3], ["-m", "ops.agents.monitoring"])
        self.assertEqual(
            command[command.index("--env-file") + 1], str(self.dir / "monitoring.env")
        )
        # Healthchecks gets each run's exit status, and its summary as the body.
        self.assertEqual(
            pings,
            [
                ("POST", f"{PING_URL}/0", "nothing new (nothing firing)"),
                ("POST", f"{PING_URL}/1", "error: send_alert: UPSTREAM_UNAVAILABLE"),
            ],
        )
        beats = [
            line
            for line in map(json.loads, self.audit.path.read_text().splitlines())
            if line["event"] == "heartbeat"
        ]
        self.assertEqual(
            [(b["exit_code"], b["ok"]) for b in beats], [(0, True), (1, True)]
        )
        self.assertNotIn("hc-ping.com", self.audit.path.read_text())  # a secret
        # The log hides quiet runs, not failed ones.
        shown = await queue.recent(self.store, hide_quiet_polls=True)
        self.assertEqual(
            [e.outcome for e in shown if e.type == "monitor_staging"],
            ["failed: error: send_alert: UPSTREAM_UNAVAILABLE"],
        )

    async def test_while_frozen_monitoring_pauses_and_healthchecks_hears_why(
        self,
    ) -> None:
        pings: list = []
        dispatcher = self.monitoring_dispatcher(pings)
        await self.store.set_freeze(True, "demo", "christopher")
        for _ in range(3):  # three slots: nothing piles up in the queue
            while await dispatcher.step():
                pass
            self.now += 300
        await self.store.set_freeze(False, "over", "christopher")
        self.assertFalse(
            [e for e in await queue.recent(self.store) if e.type == "monitor_staging"]
        )
        self.assertEqual(
            pings,
            [
                (
                    "POST",
                    f"{PING_URL}/1",
                    "paused: the freeze switch is on, so nothing is sent",
                )
            ]
            * 3,
        )
        dispatcher.script = 'print(\'{"summary": "nothing new (nothing firing)"}\')'
        while await dispatcher.step():
            pass
        self.assertEqual(pings[-1][1], f"{PING_URL}/0")

    async def test_a_failing_heartbeat_never_stops_the_dispatcher(self) -> None:
        def refuse(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("no network", request=request)

        dispatcher = self.monitoring_dispatcher([])
        dispatcher._heartbeat_transport = httpx2.MockTransport(refuse)
        dispatcher.script = 'print(\'{"summary": "nothing new (nothing firing)"}\')'
        with self.assertLogs("ops.events.dispatcher", "WARNING") as logs:
            while await dispatcher.step():
                pass
        (run,) = [
            e for e in await queue.recent(self.store) if e.type == "monitor_staging"
        ]
        self.assertEqual(run.status, "done")
        self.assertIn("Healthchecks ping failed (ConnectError)", logs.output[0])
        self.assertNotIn("hc-ping.com", "\n".join(logs.output))

    async def test_without_a_ping_url_there_is_no_heartbeat(self) -> None:
        (self.dir / "monitoring.env").write_text("LM_OPS_AGENT_IDENTITY=x\n")
        dispatcher = FakeDispatcher(
            settings(
                self.dir,
                LM_OPS_EVENTS_MONITORING_AGENT_ENV=str(self.dir / "monitoring.env"),
            ),
            self.store,
            self.audit,
            heartbeat_transport=httpx2.MockTransport(lambda r: 1 / 0),
        )
        dispatcher.commands = []
        dispatcher.script = 'print(\'{"summary": "nothing new (nothing firing)"}\')'
        while await dispatcher.step():
            pass
        # Its 5-minute run and its hourly drift check (item 15b): no heartbeat.
        self.assertEqual(
            sorted("--drift" in command for command in dispatcher.commands),
            [False, True],
        )

    async def test_deployment_agent_commands(self) -> None:
        (self.dir / "deployment.env").write_text("LM_OPS_AGENT_IDENTITY=x\n")
        dispatcher = FakeDispatcher(
            settings(
                self.dir,
                LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV=str(self.dir / "deployment.env"),
            ),
            self.store,
            self.audit,
        )
        dispatcher.commands = []
        deploy = {
            "run_id": 7,
            "request_id": "apr-0123456789ab",
            "action": "deploy",
            "target": f"commit:{SHA2}",
            "fingerprint": SHA2,
            "conclusion": "success",
            "sha": SHA2,
        }
        for event in (
            NewEvent("master_green", f"master:{SHA}", "webhook", {"head_sha": SHA}),
            NewEvent("approval_decided", "approval:7", "webhook", deploy),
            NewEvent(
                "approval_decided",
                "approval:8",
                "webhook",
                {**deploy, "action": "merge", "target": "pr:11", "sha": None},
            ),
            NewEvent(
                "approval_decided",
                "approval:9",
                "webhook",
                {**deploy, "sha": "$(reboot)"},
            ),
            # Item 14b: a branch cleanup Christopher decided.
            NewEvent(
                "approval_decided",
                "approval:10",
                "webhook",
                {
                    **deploy,
                    "request_id": "apr-00000000000a",
                    "action": "cleanup",
                    "target": "branches:3",
                    "fingerprint": "f" * 40,
                    "sha": None,
                },
            ),
            NewEvent(
                "approval_decided",
                "approval:11",
                "webhook",
                {**deploy, "action": "cleanup", "request_id": "apr-$(reboot)"},
            ),
        ):
            await queue.enqueue(self.store, event)
        while await dispatcher.step():
            pass
        # The weekly clean_branches and the hourly plan_platform (item 15b)
        # timers started with the dispatcher, last in line (maintenance).
        green, approved, cleanup, weekly, hourly = dispatcher.commands
        self.assertIn("--platform", hourly)
        self.assertEqual(green[1:3], ["-m", "ops.agents.deployment"])
        self.assertEqual(green[green.index("--sha") + 1], SHA)
        self.assertNotIn("--request-id", green)
        self.assertEqual(approved[approved.index("--sha") + 1], SHA2)
        self.assertEqual(
            approved[approved.index("--request-id") + 1], "apr-0123456789ab"
        )
        self.assertIn("--cleanup", cleanup)
        self.assertEqual(cleanup[cleanup.index("--request-id") + 1], "apr-00000000000a")
        self.assertNotIn("--sha", cleanup)
        self.assertIn("--cleanup", weekly)
        self.assertNotIn("--request-id", weekly)
        outcomes = {
            e.key: (e.status, e.outcome) for e in await queue.recent(self.store)
        }
        self.assertEqual(outcomes["approval:8"][0], "skipped")
        self.assertIn("nothing for the deployment agent", outcomes["approval:8"][1])
        self.assertEqual(outcomes["approval:9"][0], "skipped")
        self.assertEqual(outcomes["approval:11"][0], "skipped")

    async def test_the_weekly_cleanup_timer_queues_once_a_week_across_restarts(
        self,
    ) -> None:
        """Item 14b: clean_branches once per weekly slot, even if the
        dispatcher restarts in between; nothing while frozen."""
        (self.dir / "deployment.env").write_text("LM_OPS_AGENT_IDENTITY=x\n")
        env = settings(
            self.dir,
            LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV=str(self.dir / "deployment.env"),
        )
        self.assertEqual(env.cleanup_every_s, 7 * 86400)
        self.now = 2920 * 7 * 86400 + 3600  # an hour into a weekly slot

        def dispatcher() -> FakeDispatcher:
            made = FakeDispatcher(env, self.store, self.audit, clock=lambda: self.now)
            made.commands = []
            return made

        first = dispatcher()
        while await first.step():
            pass
        self.now += 3 * 86400  # same week, a new dispatcher
        second = dispatcher()
        while await second.step():
            pass
        self.assertEqual(len([c for c in first.commands if "--cleanup" in c]), 1)
        self.assertEqual([c for c in second.commands if "--cleanup" in c], [])
        await self.store.set_freeze(True, "demo", "christopher")
        self.now += 7 * 86400  # next week, frozen: nothing queued
        while await second.step():
            pass
        await self.store.set_freeze(False, "over", "christopher")
        cleanups = [
            e for e in await queue.recent(self.store) if e.type == "clean_branches"
        ]
        self.assertEqual(len(cleanups), 1)
        self.assertEqual(cleanups[0].payload, {"cleanup": True})
        self.assertEqual(cleanups[0].priority, 5)

    async def test_the_drift_timers_run_hourly_and_not_while_frozen(self) -> None:
        """Item 15b: both jobs once an hour, a restart included."""
        for name in ("deployment", "monitoring"):
            (self.dir / f"{name}.env").write_text("LM_OPS_AGENT_IDENTITY=x\n")
        env = settings(
            self.dir,
            LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV=str(self.dir / "deployment.env"),
            LM_OPS_EVENTS_MONITORING_AGENT_ENV=str(self.dir / "monitoring.env"),
        )
        self.now = 490_000 * 3600 + 60

        async def jobs() -> list[str]:
            """What a dispatcher that starts now runs, of these two jobs."""
            made = FakeDispatcher(env, self.store, self.audit, clock=lambda: self.now)
            made.commands = []
            while await made.step():
                pass
            return sorted(
                flag
                for command in made.commands
                for flag in ("--drift", "--platform")
                if flag in command
            )

        self.assertEqual(await jobs(), ["--drift", "--platform"])
        self.now += 1800
        self.assertEqual(await jobs(), [])
        self.now += 1800
        await self.store.set_freeze(True, "demo", "christopher")
        self.assertEqual(await jobs(), [])
        await self.store.set_freeze(False, "over", "christopher")
        self.assertEqual(await jobs(), ["--drift", "--platform"])

    async def test_failures_are_retried_then_parked(self) -> None:
        self.dispatcher.script = "import sys; print('post_review_comment failed', file=sys.stderr); sys.exit(1)"
        event_id, _ = await queue.enqueue(
            self.store, pr_event(11, SHA, opened=True, source="webhook")
        )
        statuses = []
        for _ in range(3):
            async with self.store.transaction() as cur:
                await cur.execute(
                    "UPDATE events SET available_at = now() WHERE id = %s", (event_id,)
                )
            event = await queue.claim(self.store, types=["pr_opened"])
            statuses.append(await self.dispatcher.handle(event))
        self.assertEqual(statuses, ["queued", "queued", "parked"])
        (parked,) = await queue.recent(self.store, status="parked")
        self.assertEqual(parked.outcome, "post_review_comment failed")

    async def test_frozen_agent_events_wait_and_a_frozen_failure_isnt_counted(
        self,
    ) -> None:
        await self.store.set_freeze(True, "demo", "christopher")
        await queue.enqueue(
            self.store, pr_event(11, SHA, opened=True, source="webhook")
        )
        while await self.dispatcher.step():
            pass
        statuses = {e.type: e.status for e in await queue.recent(self.store)}
        self.assertEqual(statuses, {"pr_opened": "queued", "poll_github": "done"})
        # A write refused by the freeze mid-run: back in the queue, attempt not counted.
        self.dispatcher.script = "import sys; sys.exit(1)"
        event = await queue.claim(self.store, types=["pr_opened"])
        self.assertEqual(await self.dispatcher.handle(event), "queued")
        (back,) = [e for e in await queue.recent(self.store) if e.type == "pr_opened"]
        self.assertEqual(back.attempts, 0)
        await self.store.set_freeze(False, "over", "christopher")
        self.dispatcher.script = "print('{}')"
        while await self.dispatcher.step():
            pass
        statuses = {e.type: e.status for e in await queue.recent(self.store)}
        self.assertEqual(statuses["pr_opened"], "done")

    async def test_bad_payloads_never_reach_a_command_line(self) -> None:
        await queue.enqueue(
            self.store,
            NewEvent("pr_updated", "pr:x:y", "poller", {"pr": "11; rm -rf ~"}),
        )
        while await self.dispatcher.step():
            pass
        (event,) = [e for e in await queue.recent(self.store) if e.type == "pr_updated"]
        self.assertEqual(
            (event.status, event.outcome), ("skipped", "event payload has no valid pr")
        )
        self.assertFalse(
            [c for c in self.dispatcher.commands if "ops.agents.review" in c]
        )


class HeartbeatSettingsTests(unittest.TestCase):
    def test_the_ping_url_file_is_private_and_holds_one_url(self) -> None:
        directory = Path(tempfile.mkdtemp())
        ping = directory / "healthchecks.url"
        ping.write_text(f"{PING_URL}\n")
        ping.chmod(0o600)
        found = settings(directory, LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE=str(ping))
        self.assertEqual(found.healthchecks_url_file, ping)
        self.assertIsNone(settings(directory).healthchecks_url_file)
        for text, mode, problem in (
            (PING_URL, 0o644, "readable by other users"),
            ("http://hc-ping.com/abc", 0o600, "should hold the check's ping URL"),
            (f"{PING_URL} extra", 0o600, "should hold the check's ping URL"),
        ):
            ping.write_text(text)
            ping.chmod(mode)
            with self.assertRaises(ConfigError) as caught:
                settings(directory, LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE=str(ping))
            self.assertIn(problem, str(caught.exception))
        with self.assertRaises(ConfigError) as caught:
            settings(
                directory,
                LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE=str(directory / "missing"),
            )
        self.assertIn("doesn't exist", str(caught.exception))
        with self.assertRaises(ConfigError):
            settings(directory, LM_OPS_EVENTS_MONITOR_EVERY_S="30")


class DispatcherHelperTests(unittest.TestCase):
    def test_handlers_get_no_lm_ops_variables(self) -> None:
        with mock.patch.dict(
            os.environ, {"LM_OPS_AGENT_KEY_FILE": "/elsewhere", "HOME": "/home/lmops"}
        ):
            env = handler_env()
        self.assertNotIn("LM_OPS_AGENT_KEY_FILE", env)
        self.assertEqual(env["HOME"], "/home/lmops")
        # Every agent looks at the same circuit breakers (item 16a).
        self.assertEqual(
            env["LM_OPS_CONNECTIONS_DIR"],
            "/home/lmops/.local/state/lm-ops/connections",
        )

    def test_summaries(self) -> None:
        self.assertEqual(
            summarize('{"summary": "checked 3 run(s)"}', "", 0), "checked 3 run(s)"
        )
        self.assertEqual(
            summarize(
                '{"decision": "escalate", "actions": [], "error": "FROZEN: no"}', "", 1
            ),
            "escalate; error: FROZEN: no",
        )
        self.assertEqual(
            summarize("", "Traceback...\nValueError: bad\n", 1), "ValueError: bad"
        )
        self.assertEqual(summarize("", "", 3), "exit code 3")


class PollerAccessTests(unittest.IsolatedAsyncioTestCase):
    """The poller's identity sees one read tool per server, with what it reads."""

    async def asyncSetUp(self) -> None:
        from ops.common.auth import KeyVerifier, load_identities
        from ops.common.policy import Policy
        from ops.servers.cicd.server import build_server as build_cicd
        from ops.servers.git.server import build_server as build_git
        from ops.tests.support import (
            POLICY_FILE,
            FakeGitHub,
            PullRequestGitHub,
            make_git_service,
            make_service,
            write_identities,
        )

        tmp = Path(tempfile.mkdtemp())
        self.keys = write_identities(tmp, ["event-poller", "incident-agent-staging"])
        verifier = KeyVerifier(load_identities(tmp / "identities.json"))
        policy = Policy.from_file(POLICY_FILE)
        self.cicd_service = make_service(FakeGitHub())
        github = PullRequestGitHub()
        github.add_pr(11)
        self.git_service = make_git_service(github)
        self.cicd = build_cicd(
            self.cicd_service,
            verifier=verifier,
            audit=AuditLog(tmp / "audit", "cicd"),
            policy=lambda: policy,
        )
        self.git = build_git(
            self.git_service,
            verifier=verifier,
            audit=AuditLog(tmp / "audit", "git"),
            policy=lambda: policy,
        )

    async def asyncTearDown(self) -> None:
        await self.cicd_service.github.aclose()
        await self.git_service.github.aclose()

    async def call(self, server, url: str, command: str, tool=None, **arguments):
        from ops.console.call import run
        from ops.tests.support import running_app

        async with running_app(server) as app:
            return await run(
                url,
                self.keys["event-poller"],
                command,
                tool,
                arguments,
                transport=httpx2.ASGITransport(app=app),
            )

    async def test_one_read_tool_on_each_server(self) -> None:
        cicd_url, git_url = "http://127.0.0.1:18101/mcp", "http://127.0.0.1:18102/mcp"
        self.assertEqual(
            (await self.call(self.cicd, cicd_url, "tools"))[1], ["list_workflow_runs"]
        )
        self.assertEqual(
            (await self.call(self.git, git_url, "tools"))[1], ["list_pull_requests"]
        )
        _, runs = await self.call(
            self.cicd,
            cicd_url,
            "call",
            "list_workflow_runs",
            status="completed",
            limit=30,
        )
        run = runs["runs"][0]
        for field in (
            "id",
            "attempt",
            "workflow_file",
            "event",
            "branch",
            "commit_sha",
            "conclusion",
            "updated_at",
            "from_fork",
        ):
            self.assertIn(field, run)
        self.assertEqual(run["workflow_file"], ".github/workflows/ci.yml")
        _, prs = await self.call(
            self.git, git_url, "call", "list_pull_requests", state="open", limit=30
        )
        (pr,) = prs["pull_requests"]
        self.assertEqual(
            (pr["number"], pr["from_fork"], pr["draft"]), (11, False, False)
        )
        self.assertTrue(pr["updated_at"])
        code, refused = await self.call(
            self.cicd, cicd_url, "call", "get_run_logs", run_id=1
        )
        self.assertEqual((code, refused["error"]["code"]), (1, "PERMISSION_DENIED"))
