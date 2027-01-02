"""Item 16b: the servers under load. Conditional requests, shared fetches, kept
connections, call limits, latency figures and the load test itself."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

import httpx2

from ops.agents import health, resilience
from ops.agents.mcp import McpSession
from ops.bench import __main__ as bench
from ops.bench import fake_github
from ops.common import github as github_module
from ops.common.audit import AuditLog, SecurityMonitor
from ops.common.cache import TTLCache
from ops.common.errors import ErrorCode, OpsError
from ops.common.github import AppInstallationAuth, GitHubClient, StaticTokenAuth
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.common.ratelimit import STORE_PAUSE_S, RateLimiter
from ops.common.store import Store, StoreError, StoreSettings
from ops.metrics import latency
from ops.servers.cicd.server import build_server
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import (
    POLICY_FILE,
    REPO_ROOT,
    FakeGitHub,
    make_service,
    running_app,
)

REPO = "cmalili/loan-manager"
CONSOLE = "operator-console"


def limited_policy(calls: int, **roles: int) -> Policy:
    text = POLICY_FILE.read_text().replace(
        "  calls_per_minute: 60", f"  calls_per_minute: {calls}"
    )
    return Policy.from_text(text)


class GitHubAnswers:
    """A scripted api.github.com with ETags."""

    def __init__(self) -> None:
        self.body: Any = {"n": 1}
        self.requests: list[httpx2.Request] = []
        self.script: list[Any] = []  # an exception type, or a Response
        self.headers: dict[str, str] = {}
        self.delay = 0.0
        self.now = self.most = 0

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.now -= 1
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, type):
                raise step("made up by the test", request=request)
            return step
        etag = f'W/"{json.dumps(self.body)}"'
        if request.headers.get("if-none-match") == etag:
            return httpx2.Response(304, headers=self.headers | {"etag": etag})
        return httpx2.Response(
            200, json=self.body, headers=self.headers | {"etag": etag}
        )


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class GitHubClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.github = GitHubAnswers()
        self.clock = Clock()
        self.client = GitHubClient(
            REPO,
            StaticTokenAuth("t"),
            http=httpx2.AsyncClient(transport=httpx2.MockTransport(self.github)),
            clock=self.clock,
        )
        self.addAsyncCleanup(self.client.aclose)
        logs = mock.patch.object(github_module, "logger")
        self.logger = logs.start()
        self.addCleanup(logs.stop)

    async def refusal(self, *args: Any, **kwargs: Any) -> OpsError:
        with self.assertRaises(OpsError) as caught:
            await self.client.get_json(*args, **kwargs)
        return caught.exception

    async def test_an_unchanged_answer_is_asked_for_conditionally(self) -> None:
        first = await self.client.get_json("/x", {"page": 1})
        first["n"] = "changed by the caller"  # must not reach the next one
        self.assertEqual(await self.client.get_json("/x", {"page": 1}), {"n": 1})
        sent = [r.headers.get("if-none-match") for r in self.github.requests]
        self.assertEqual(sent, [None, 'W/"{"n": 1}"'])
        self.github.body = {"n": 2}
        self.assertEqual(await self.client.get_json("/x", {"page": 1}), {"n": 2})
        self.assertEqual(await self.client.get_json("/x", {"page": 1}), {"n": 2})

    async def test_other_questions_scopes_and_formats_have_their_own_answer(
        self,
    ) -> None:
        await self.client.get_json("/x", {"page": 1})
        await self.client.get_json("/x", {"page": 2})
        await self.client.get_json("/x", {"page": 1}, scope="write")
        await self.client.get_text("/x", {"page": 1})
        self.assertEqual(
            [r.headers.get("if-none-match") for r in self.github.requests], [None] * 4
        )

    async def test_writes_are_never_conditional(self) -> None:
        await self.client.get_json("/x")
        await self.client.send("POST", "/x", {"a": 1})
        await self.client.send("POST", "/x", {"a": 1})
        for request in self.github.requests[1:]:
            self.assertNotIn("if-none-match", request.headers)

    async def test_what_is_remembered_has_a_limit(self) -> None:
        self.github.body = "x" * 1000
        with mock.patch.object(github_module, "MAX_ETAG_BYTES", 3500):
            for page in range(5):
                await self.client.get_json("/x", {"page": page})
            self.assertEqual(len(self.client._known), 3)
            self.assertLessEqual(self.client._known_bytes, 3500)
            await self.client.get_json("/x", {"page": 4})  # the newest is still there
            self.assertIn("if-none-match", self.github.requests[-1].headers)
            await self.client.get_json("/x", {"page": 0})  # the oldest is gone
            self.assertNotIn("if-none-match", self.github.requests[-1].headers)
        with mock.patch.object(github_module, "MAX_ETAG_BODY", 10):
            await self.client.get_json("/big")
            await self.client.get_json("/big")
            self.assertNotIn("if-none-match", self.github.requests[-1].headers)

    async def test_a_used_up_limit_stops_requests_until_the_reset(self) -> None:
        self.github.headers = {
            "x-ratelimit-limit": "5000",
            "x-ratelimit-remaining": "0",
            "x-ratelimit-reset": str(int(self.clock.now) + 600),
        }
        self.assertEqual(await self.client.get_json("/x"), {"n": 1})  # the last one
        error = await self.refusal("/y")
        self.assertEqual(error.code, ErrorCode.UPSTREAM_RATE_LIMITED)
        self.assertEqual(error.retry_after_s, 600)
        self.assertEqual(len(self.github.requests), 1)
        self.assertEqual(
            self.client.quota.describe(),
            {"limit": 5000, "remaining": 0, "paused_s": 600},
        )
        self.clock.now += 601
        self.github.headers["x-ratelimit-remaining"] = "4999"
        self.github.headers["x-ratelimit-reset"] = str(int(self.clock.now) + 3600)
        await self.client.get_json("/y")
        self.assertEqual(self.client.quota.describe()["remaining"], 4999)

    async def test_too_many_at_once_pauses_for_the_time_github_names(self) -> None:
        """A secondary limit: the hour's reset has nothing to do with it."""
        headers = {
            "x-ratelimit-remaining": "4000",
            "x-ratelimit-reset": str(int(self.clock.now) + 3000),
        }
        message = {"message": "You have exceeded a secondary rate limit"}
        for extra, wait in (({"retry-after": "30"}, 30), ({}, 60)):
            self.github.script = [
                httpx2.Response(403, json=message, headers=headers | extra)
            ]
            self.assertEqual((await self.refusal("/x")).retry_after_s, wait)
            asked = len(self.github.requests)
            self.assertEqual((await self.refusal("/x")).retry_after_s, wait)
            self.assertEqual(len(self.github.requests), asked)
            self.clock.now += wait + 1

    async def test_a_low_limit_is_logged_once_an_hour(self) -> None:
        self.github.headers = {
            "x-ratelimit-limit": "5000",
            "x-ratelimit-remaining": "400",
            "x-ratelimit-reset": str(int(self.clock.now) + 600),
        }
        for _ in range(3):
            await self.client.get_json("/x")
        self.assertEqual(self.logger.warning.call_count, 1)
        # Other resources (search) have their own limits, which don't count here.
        self.github.headers |= {
            "x-ratelimit-resource": "search",
            "x-ratelimit-remaining": "0",
        }
        await self.client.get_json("/x")
        self.assertEqual(self.client.quota.wait_s(), 0)

    async def test_a_read_survives_a_connection_github_just_closed(self) -> None:
        self.github.script = [httpx2.RemoteProtocolError]
        self.assertEqual(await self.client.get_json("/x"), {"n": 1})
        self.github.script = [httpx2.RemoteProtocolError]
        with self.assertRaises(OpsError) as caught:
            await self.client.send("POST", "/x", {})
        self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_UNAVAILABLE)
        writes = [r for r in self.github.requests if r.method == "POST"]
        self.assertEqual(len(writes), 1)

    async def test_at_most_ten_requests_at_a_time(self) -> None:
        self.github.delay = 0.01
        await asyncio.gather(*(self.client.get_json(f"/{n}") for n in range(40)))
        self.assertEqual(self.github.most, github_module.CONCURRENT_REQUESTS)

    async def test_requests_that_start_together_share_one_new_token(self) -> None:
        tokens = []

        async def api(request: httpx2.Request) -> httpx2.Response:
            await asyncio.sleep(0.01)
            if request.url.path.endswith("/installation"):
                return httpx2.Response(200, json={"id": 7})
            tokens.append(json.loads(request.content)["permissions"])
            return httpx2.Response(
                201, json={"token": "ghs_x", "expires_at": "2100-01-01T00:00:00Z"}
            )

        auth = AppInstallationAuth(
            1, "", REPO, {"read": {"actions": "read"}, "write": {"actions": "write"}}
        )
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(api)) as http:
            with mock.patch.object(AppInstallationAuth, "_app_jwt", lambda _: "jwt"):
                found = await asyncio.gather(
                    *(auth.token(http, "read") for _ in range(5)),
                    *(auth.token(http, "write") for _ in range(5)),
                )
        self.assertEqual(set(found), {"ghs_x"})
        self.assertEqual(len(tokens), 2)  # one per scope


class SharedFetchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.cache = TTLCache(clock=self.clock)
        self.calls = 0
        self.gate = asyncio.Event()

    async def fetch(self) -> int:
        self.calls += 1
        number = self.calls
        await self.gate.wait()
        return number

    async def asked(self, count: int = 1) -> list[asyncio.Task[Any]]:
        tasks = [
            asyncio.create_task(self.cache.get("k", 60, self.fetch))
            for _ in range(count)
        ]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return tasks

    async def test_callers_at_the_same_time_share_one_fetch(self) -> None:
        tasks = await self.asked(10)
        self.gate.set()
        found = await asyncio.gather(*tasks)
        self.assertEqual({value for value, _ in found}, {1})
        self.assertEqual({fresh.source for _, fresh in found}, {"live"})
        self.assertEqual(self.calls, 1)

    async def test_a_caller_that_gives_up_doesnt_spoil_it(self) -> None:
        first, second = await self.asked(2)
        first.cancel()
        self.gate.set()
        self.assertEqual((await second)[0], 1)
        self.assertEqual(self.calls, 1)

    async def test_a_write_in_the_meantime_wins(self) -> None:
        """A fetch from before a write mustn't be kept as the state after it."""
        (old,) = await self.asked()
        self.cache.invalidate("k")
        (new,) = await self.asked()
        self.gate.set()
        self.assertEqual(((await old)[0], (await new)[0]), (1, 2))
        self.assertEqual((await self.cache.get("k", 60, self.fetch))[0], 2)
        self.gate.clear()
        self.clock.now += 61
        (old,) = await self.asked()
        self.cache.put("k", "fresh")
        self.gate.set()
        await old
        self.assertEqual((await self.cache.get("k", 60, self.fetch))[0], "fresh")

    async def test_a_failure_reaches_everyone_and_isnt_kept(self) -> None:
        async def fail() -> int:
            self.calls += 1
            await asyncio.sleep(0)
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, "down")

        results = await asyncio.gather(
            *(self.cache.get("k", 60, fail) for _ in range(3)), return_exceptions=True
        )
        self.assertTrue(all(isinstance(r, OpsError) for r in results))
        self.assertEqual(self.calls, 1)
        self.gate.set()
        self.assertEqual((await self.cache.get("k", 60, self.fetch))[0], 2)


class ParallelTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_jobs_of_several_runs_are_read_at_once_and_in_order(self) -> None:
        fake = FakeGitHub()
        service = make_service(fake)
        running = most = 0
        original = service._jobs

        async def jobs(run: dict[str, Any]) -> Any:
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1
            return await original(run)

        with mock.patch.object(service, "_jobs", jobs):
            status = await service.pipeline_status(
                branch="chore/ci-pipeline",
                pr=None,
                commit=None,
                workflow=None,
                limit=5,
                include_jobs=True,
            )
        self.assertGreater(len(status.runs), 1)
        self.assertEqual(most, len(status.runs))
        one_by_one = [
            [j.id for j in run.jobs or []]
            for run in (
                await make_service(FakeGitHub()).pipeline_status(
                    branch="chore/ci-pipeline",
                    pr=None,
                    commit=None,
                    workflow=None,
                    limit=5,
                    include_jobs=True,
                )
            ).runs
        ]
        self.assertEqual(
            [[j.id for j in r.jobs or []] for r in status.runs], one_by_one
        )


@needs_store
class KeptConnectionTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.kept = Store(self.store.settings, keep=2)
        self.addAsyncCleanup(self.kept.aclose)

    async def pid(self) -> int:
        async with self.kept.transaction() as cur:
            await cur.execute("SELECT pg_backend_pid() AS pid")
            return (await cur.fetchone())["pid"]

    async def end(self, pid: int) -> None:
        async with self.store.transaction() as cur:
            await cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
        await asyncio.sleep(0.05)

    async def test_operations_reuse_a_connection(self) -> None:
        first = await self.pid()
        self.assertEqual(await self.pid(), first)
        row = await self.kept.statement("SELECT pg_backend_pid() AS pid", {})
        self.assertEqual(row["pid"], first)
        # Without `keep` each operation still has its own.
        pids = set()
        for _ in range(2):
            async with self.store.transaction() as cur:
                await cur.execute("SELECT pg_backend_pid() AS pid")
                pids.add((await cur.fetchone())["pid"])
        self.assertEqual(len(pids), 2)

    async def test_no_more_than_allowed_are_kept(self) -> None:
        async def slow() -> None:
            async with self.kept.transaction() as cur:
                await cur.execute("SELECT pg_sleep(0.05)")

        await asyncio.gather(*(slow() for _ in range(5)))
        self.assertEqual(len(self.kept._idle), 2)

    async def test_a_restarted_database_goes_unnoticed(self) -> None:
        await self.end(await self.pid())
        second = await self.pid()
        await self.end(second)
        row = await self.kept.statement("SELECT pg_backend_pid() AS pid", {})
        self.assertNotEqual(row["pid"], second)

    async def test_a_failed_operation_leaves_nothing_behind(self) -> None:
        first = await self.pid()
        with self.assertRaises(StoreError):
            async with self.kept.transaction() as cur:
                await cur.execute(
                    "INSERT INTO cursors (name, value) VALUES ('half', '{}')"
                )
                await cur.execute("SELECT no_such_column")
        with self.assertRaises(RuntimeError):
            async with self.kept.transaction() as cur:
                await cur.execute(
                    "INSERT INTO cursors (name, value) VALUES ('half', '{}')"
                )
                raise RuntimeError("the caller's own")
        self.assertEqual(await self.pid(), first)  # still good
        row = await self.kept.statement("SELECT count(*) AS n FROM cursors", {})
        self.assertEqual(row["n"], 0)

    async def test_an_operation_cut_off_midway_closes_its_connection(self) -> None:
        async def long() -> None:
            async with self.kept.transaction() as cur:
                await cur.execute("SELECT pg_sleep(30)")

        task = asyncio.create_task(long())
        await asyncio.sleep(0.1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        async with self.kept.transaction() as cur:
            await cur.execute("SELECT 1 AS one")
            self.assertEqual((await cur.fetchone())["one"], 1)


class MemoryLimitTests(unittest.IsolatedAsyncioTestCase):
    """The bucket itself, in this process (no store)."""

    def setUp(self) -> None:
        self.clock = Clock(1000.0)
        self.policy = limited_policy(6)  # one every ten seconds
        self.limiter = RateLimiter(None, "cicd", lambda: self.policy, clock=self.clock)

    async def ran(self, times: int, who: str = CONSOLE) -> int:
        results = [await self.limiter.check(who, "a_tool") for _ in range(times)]
        return sum(r is None for r in results)

    async def test_a_burst_then_the_average(self) -> None:
        self.assertEqual(await self.ran(10), 6)
        refusal = await self.limiter.check(CONSOLE, "get_pipeline_status")
        assert refusal is not None
        self.assertEqual(refusal.code, ErrorCode.RATE_LIMITED)
        self.assertEqual(refusal.retry_after_s, 10)
        self.assertTrue(refusal.retry_safe)
        self.assertIn("get_pipeline_status was not run", refusal.message)
        self.clock.now += 9
        self.assertEqual(await self.ran(1), 0)
        self.clock.now += 1.1
        self.assertEqual(await self.ran(3), 1)
        self.clock.now += 3600  # never more than a minute's worth
        self.assertEqual(await self.ran(10), 6)

    async def test_everyone_has_their_own(self) -> None:
        self.assertEqual(await self.ran(10), 6)
        self.assertEqual(await self.ran(10, "pr-review-agent"), 6)

    def test_the_policys_numbers(self) -> None:
        policy = Policy.from_file(POLICY_FILE)
        for who in policy.identities:
            self.assertEqual(policy.calls_per_minute(who), 60, who)
        text = POLICY_FILE.read_text()
        own = text.replace(
            "limits: { writes_per_hour: 10 }",
            "limits: { writes_per_hour: 10, calls_per_minute: 90 }",
        )
        self.assertNotEqual(own, text)
        policy = Policy.from_text(own)
        self.assertEqual(policy.calls_per_minute("incident-agent-staging"), 90)
        self.assertEqual(policy.writes_per_hour("incident-agent-staging"), 10)
        self.assertEqual(policy.calls_per_minute("pr-review-agent"), 60)
        without = text.replace("  calls_per_minute: 60\n", "")
        self.assertEqual(Policy.from_text(without).calls_per_minute(CONSOLE), 60)
        for bad in ("0", "-1", "6001", "1.5", "true", "many"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Policy.from_text(
                    text.replace("calls_per_minute: 60", f"calls_per_minute: {bad}")
                )


@needs_store
class StoredLimitTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.policy = limited_policy(30)
        self.kept = Store(self.store.settings, keep=4)
        self.addAsyncCleanup(self.kept.aclose)

    def limiter(self, server: str = "cicd", **options: Any) -> RateLimiter:
        return RateLimiter(self.kept, server, lambda: self.policy, **options)

    async def test_two_copies_of_a_server_share_the_bucket(self) -> None:
        copies = [self.limiter(), self.limiter()]
        results = await asyncio.gather(
            *(copies[n % 2].check(CONSOLE, "a_tool") for n in range(50))
        )
        # A call more may fit: the bucket fills up while the test runs.
        self.assertIn(sum(r is None for r in results), (30, 31))
        self.assertIsNone(await self.limiter("git").check(CONSOLE, "a_tool"))

    async def test_it_fills_up_and_waiting_isnt_made_longer(self) -> None:
        limiter = self.limiter()
        for _ in range(40):
            last = await limiter.check(CONSOLE, "a_tool")
        assert last is not None
        self.assertLessEqual(last.retry_after_s, 2)
        async with self.store.transaction() as cur:
            await cur.execute("UPDATE rate_buckets SET at = at - interval '10 seconds'")
        ran = [await limiter.check(CONSOLE, "a_tool") is None for _ in range(8)]
        self.assertIn(sum(ran), (5, 6))

    async def test_without_the_store_it_counts_in_memory(self) -> None:
        clock = Clock(1000.0)
        gone = StoreSettings(port=1, password_file=self.store.settings.password_file)
        self.policy = limited_policy(5)
        limiter = RateLimiter(Store(gone), "cicd", lambda: self.policy, clock=clock)
        with self.assertLogs("ops.common.ratelimit", "WARNING") as logs:
            ran = [await limiter.check(CONSOLE, "a_tool") is None for _ in range(9)]
        self.assertEqual(sum(ran), 5)
        self.assertEqual(len(logs.output), 1)  # asked once, then left alone
        clock.now += STORE_PAUSE_S + 1
        limiter.store = self.kept  # it's back
        self.assertIsNone(await limiter.check(CONSOLE, "a_tool"))
        row = await self.kept.statement("SELECT count(*) AS n FROM rate_buckets", {})
        self.assertEqual(row["n"], 1)

    async def test_before_init_adds_the_table_it_counts_in_memory(self) -> None:
        async with self.store.transaction() as cur:
            await cur.execute("DROP TABLE rate_buckets")
        with self.assertLogs("ops.common.ratelimit", "WARNING"):
            self.assertIsNone(await self.limiter().check(CONSOLE, "a_tool"))


class LimitedServerTests(unittest.IsolatedAsyncioTestCase):
    """A whole server with a small limit, and an agent that runs into it."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audit = AuditLog(Path(tmp.name), "cicd")
        self.addCleanup(self.audit.close)
        self.clock = Clock(1000.0)
        self.policy = limited_policy(6)
        monitor = SecurityMonitor(self.audit)
        policy = lambda: self.policy  # noqa: E731
        self.server = build_server(
            make_service(FakeGitHub()),
            audit=self.audit,
            policy=policy,
            monitor=monitor,
            identity=lambda: CONSOLE,
            guard=WriteGuard(
                None,
                "cicd",
                policy,
                limiter=RateLimiter(None, "cicd", policy, clock=self.clock),
            ),
        )
        for name in ("ops.agents.resilience", "ops.common.audit"):
            logs = mock.patch(f"{name}.logger")
            logs.start()
            self.addCleanup(logs.stop)

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.audit.path.read_text().splitlines()]

    async def use(self, job: Any, **options: Any) -> Any:
        async with running_app(self.server) as app:
            async with McpSession(
                "http://127.0.0.1:18101/mcp",
                "key",
                identity=CONSOLE,
                correlation_id="limit-12345678",
                transport=httpx2.ASGITransport(app=app),
                **options,
            ) as session:
                return await job(session)

    async def test_a_loop_is_refused_audited_and_raises_an_alert(self) -> None:
        once = resilience.RetryPolicy(attempts=1)

        async def loop(session: McpSession) -> list[str | None]:
            return [
                (await session.call("get_pipeline_status", {})).error_code
                for _ in range(12)
            ]

        codes = await self.use(loop, retry=once)
        self.assertEqual(codes, [None] * 6 + ["RATE_LIMITED"] * 6)
        calls = [e for e in self.lines() if "outcome" in e]
        self.assertEqual([e["outcome"] for e in calls], ["ok"] * 6 + ["refused"] * 6)
        (alert,) = [e for e in self.lines() if e.get("event") == "security_alert"]
        self.assertEqual(
            (alert["alert"], alert["identity"]), ("rate_limited_burst", CONSOLE)
        )

    async def test_the_agent_waits_as_told_and_then_goes_on(self) -> None:
        """Also for a write: a refused call never ran."""
        waits = []

        async def sleep(seconds: float) -> None:
            waits.append(seconds)
            self.clock.now += seconds

        async def job(session: McpSession) -> list[bool]:
            outcomes = [await session.call("get_pipeline_status", {}) for _ in range(7)]
            write = await session.call(
                "log_audit_event", {"kind": "note", "summary": "after the wait"}
            )
            # Refused for another reason (no store for the write budget), so it
            # did get through the limit.
            outcomes_ok = [o.ok for o in outcomes]
            return [*outcomes_ok, write.error_code == "UPSTREAM_UNAVAILABLE"]

        self.assertEqual(await self.use(job, sleep=sleep), [True] * 8)
        self.assertEqual(waits, [10, 10])

    async def test_resources_and_prompts_count_too(self) -> None:
        async def job(session: McpSession) -> Any:
            for _ in range(6):
                await session.call("get_pipeline_status", {})
            return await session.prompt("triage-pipeline-failure", {"run_id": "1"})

        from ops.agents.mcp import SessionError

        async def caught(session: McpSession) -> str:
            try:
                await job(session)
            except SessionError as err:
                return err.message
            return "no error"

        self.assertIn("RATE_LIMITED", await self.use(caught))
        self.assertEqual(
            self.lines()[-1]["error_code"] or self.lines()[-1].get("alert"),
            "RATE_LIMITED",
        )


class ConnectionOptionTests(unittest.TestCase):
    def test_only_plain_http_on_this_machine_skips_the_certificates(self) -> None:
        options = resilience.connection_options("http://127.0.0.1:18101/mcp")
        self.assertFalse(options["trust_env"])
        self.assertTrue(options["verify"].check_hostname)  # strict, and trusts nobody
        self.assertEqual(options["verify"].cert_store_stats()["x509_ca"], 0)
        for url in ("https://127.0.0.1/mcp", "http://ops.example/mcp", ""):
            self.assertEqual(resilience.connection_options(url), {}, url)


class HealthTableTests(unittest.TestCase):
    def test_what_github_still_allows(self) -> None:
        for quota, shown in (
            (None, "-"),
            ({"limit": None, "remaining": None, "paused_s": 0}, "-"),
            ({"limit": 5000, "remaining": 4987, "paused_s": 0}, "4987/5000"),
            ({"limit": 5000, "remaining": 0, "paused_s": 300}, "paused 300 s"),
        ):
            with self.subTest(quota=quota):
                state = health.ServerState(
                    "cicd",
                    resilience.Health(True, 2.0, "ok", quota),
                    resilience.Circuit("http://127.0.0.1:18101/mcp"),
                )
                line = health.render([state], time.time()).splitlines()[-1]
                self.assertEqual(line.split("  ")[-1].strip(), shown)


class LatencyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.now = 1_800_000_000.0  # 2027-01-15 08:00 UTC

    def write(self, server: str, entries: list[tuple[float, str, float, str]]) -> None:
        """(hours ago, tool, duration, outcome), as the servers write them."""
        clock = Clock()
        entries = sorted(entries, key=lambda e: -e[0])
        clock.now = self.now - entries[0][0] * 3600
        log = AuditLog(self.folder, server, clock=clock)
        for hours, tool, ms, outcome in entries:
            clock.now = self.now - hours * 3600
            log.write(
                {
                    "identity": CONSOLE,
                    "target": tool,
                    "outcome": outcome,
                    "duration_ms": ms,
                }
            )
        log.write({"event": "server_started"})
        log.close()

    def run_it(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = latency.main(["--audit-dir", str(self.folder), *args], now=self.now)
        return code, out.getvalue()

    def test_percentiles_are_durations_of_real_calls(self) -> None:
        ordered = [float(n) for n in range(1, 101)]
        self.assertEqual(
            [latency.percentile(ordered, p) for p in (50, 95, 99, 100)],
            [50, 95, 99, 100],
        )
        self.assertEqual(latency.percentile([7.0], 99), 7)

    def test_per_tool_over_todays_and_older_files(self) -> None:
        calls = [(1.0, "fast", float(n), "ok") for n in range(1, 21)]
        calls += [(20.0, "slow", 900.0, "ok"), (1.0, "slow", 1500.0, "error")]
        calls += [(1.0, "slow", 0.1, "refused"), (40.0, "slow", 9999.0, "ok")]
        self.write("cicd", calls)
        self.write("git", [(2.0, "other", 5.0, "ok")])
        self.assertTrue(list(self.folder.glob("cicd-*.jsonl.gz")))
        code, text = self.run_it("--json")
        rows = {(r["server"], r["name"]): r for r in json.loads(text)}
        self.assertEqual(code, 0)
        self.assertEqual(
            set(rows), {("cicd", "slow"), ("cicd", "fast"), ("git", "other")}
        )
        slow, fast = rows["cicd", "slow"], rows["cicd", "fast"]
        # The refused call never ran, and the oldest one is out of the day.
        self.assertEqual((slow["calls"], slow["errors"], slow["refused"]), (3, 1, 1))
        self.assertEqual((slow["p50_ms"], slow["slowest_ms"]), (900, 1500))
        self.assertEqual((fast["p50_ms"], fast["p95_ms"], fast["p99_ms"]), (10, 19, 20))

        _, older = self.run_it("--since", "3d", "--until", "30h", "--json")
        self.assertEqual([r["slowest_ms"] for r in json.loads(older)], [9999])
        _, text = self.run_it("--server", "git")
        self.assertIn("1 calls, ", text)
        self.assertNotIn("slow ", text.split("\n", 2)[2])
        _, text = self.run_it("--by", "identity")
        self.assertIn(CONSOLE, text)

    def test_a_damaged_line_is_skipped(self) -> None:
        self.write("cicd", [(1.0, "fast", 5.0, "ok")])
        with (self.folder / "cicd.jsonl").open("a") as out:
            out.write('{"ts":"2027-01-15T07:59:00.000Z","duration_ms\n[1]\n')
        code, text = self.run_it("--json")
        self.assertEqual((code, len(json.loads(text))), (0, 1))
        with gzip.open(self.folder / "git-2027-01-15.jsonl.gz", "wt") as out:
            out.write("not json\n")
        self.assertEqual(self.run_it()[0], 0)

    def test_wrong_periods(self) -> None:
        for args in (["--since", "0h"], ["--since", "1w"], ["--until", "24h"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.run_it(*args)
        self.assertEqual(self.run_it("--audit-dir", "/nowhere")[0], 2)


class BenchTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_stand_in_counts_like_github(self) -> None:
        app = fake_github.build(0)
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://gh"
        ) as http:
            first = await http.get("/repos/bench/bench/pulls", params={"state": "open"})
            again = await http.get(
                "/repos/bench/bench/pulls",
                params={"state": "open"},
                headers={"If-None-Match": first.headers["etag"]},
            )
            self.assertEqual((first.status_code, again.status_code), (200, 304))
            self.assertEqual((await http.get("/nothing")).status_code, 404)
            counted = (await http.get("/_bench")).json()
            self.assertEqual(counted, {"requests": 3, "counted": 2, "limited": 0})
            await http.post("/_bench", params={"limit": "on"})
            self.assertEqual((await http.get("/nothing")).status_code, 403)

    def test_it_only_ever_drops_a_scratch_database(self) -> None:
        for name in ("lmops_ops", "lmops_bench_", "lmops_bench_1;x", "postgres"):
            with self.subTest(name=name), self.assertRaises(bench.BenchError):
                bench.scratch_database(StoreSettings(), name, create=False)

    def test_the_servers_it_starts_get_nothing_of_the_real_ones(self) -> None:
        real = {"LM_OPS_CICD_APP_KEY_FILE": "/secret", "HTTPS_PROXY": "http://p"}
        with mock.patch.dict("os.environ", real):
            env = bench._environment(None, "", Path("/tmp/home"))
        self.assertNotIn("LM_OPS_CICD_APP_KEY_FILE", env)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertEqual(env["HOME"], "/tmp/home")

    async def test_the_whole_load_test_on_this_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            numbers = await asyncio.to_thread(
                bench.measure, "now", REPO_ROOT, Path(tmp) / "now", None, 0
            )
        self.assertEqual(numbers["together"]["github"], 6)  # not 60
        self.assertEqual(numbers["unchanged"]["counted"], 0)
        self.assertEqual(numbers["limited"]["github"], 1)
        self.assertLess(numbers["loop"]["ran"], 80)
        self.assertNotIn("write", numbers)  # no store
        text = bench.table(numbers, numbers, ("a", "b"))
        self.assertEqual(len(text.splitlines()), len(bench.ROWS) + 2)


if __name__ == "__main__":
    unittest.main()
