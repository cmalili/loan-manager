"""Item 16a: what agents do when a server is slow, failing or gone."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

import httpx2

from ops.agents import health, resilience
from ops.agents.mcp import McpSession, SessionError
from ops.agents.resilience import (
    CLOSED,
    FAILURES_TO_OPEN,
    HALF_OPEN,
    LONGEST_PAUSE_S,
    OPEN,
    CircuitBreaker,
    CircuitOpen,
    RetryPolicy,
    answer_limit,
    check_health,
    exit_code,
    health_client,
    server_name,
)
from ops.agents.runtime import Limits, run_tool_loop
from ops.agents.spend import SpendLedger
from ops.events import __main__ as events_cli
from ops.tests.support import REPO_ROOT, running_app
from ops.tests.toy_server import build

URL = "http://127.0.0.1:18101/mcp"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class BreakerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "connections"
        self.clock = Clock()
        self.breaker = self.another()
        logs = mock.patch.object(resilience, "logger")
        self.logger = logs.start()
        self.addCleanup(logs.stop)

    def another(self) -> CircuitBreaker:
        """The same server's breaker, as another process sees it."""
        return CircuitBreaker(URL, folder=self.folder, clock=self.clock)

    def fail(self, times: int) -> None:  # type: ignore[override]
        for _ in range(times):
            self.breaker.failed("nothing is listening")

    def test_it_opens_after_four_failures_in_a_row_for_every_process(self) -> None:
        self.fail(FAILURES_TO_OPEN - 1)
        self.assertFalse(self.another().admit())
        self.fail(1)
        with self.assertRaises(CircuitOpen) as refused:
            self.another().admit()
        self.assertEqual(refused.exception.wait_s, 30)
        self.assertEqual(str(refused.exception), "nothing is listening")

    def test_an_answer_ends_the_streak(self) -> None:
        self.fail(FAILURES_TO_OPEN - 1)
        self.another().worked()
        self.fail(FAILURES_TO_OPEN - 1)
        self.assertEqual(self.breaker.read().state, CLOSED)

    def test_old_failures_dont_count(self) -> None:
        self.fail(FAILURES_TO_OPEN - 1)
        self.clock.now += resilience.STREAK_S + 1
        self.fail(1)
        circuit = self.breaker.read()
        self.assertEqual((circuit.state, circuit.failures), (CLOSED, 1))
        self.assertEqual(circuit.down_since, self.clock.now)

    def test_after_the_pause_one_process_checks_and_the_others_wait(self) -> None:
        self.fail(FAILURES_TO_OPEN)
        self.clock.now += 30
        self.assertTrue(self.breaker.admit())
        with self.assertRaises(CircuitOpen):
            self.another().admit()
        # The process that was checking died: after its lease, another one may.
        self.clock.now += resilience.CHECK_LEASE_S
        self.assertTrue(self.another().admit())

    def test_the_pause_doubles_up_to_two_minutes(self) -> None:
        self.fail(FAILURES_TO_OPEN)
        pauses = []
        for _ in range(4):
            circuit = self.breaker.read()
            pauses.append((circuit.retry_at or 0) - self.clock.now)
            self.clock.now = circuit.retry_at or 0
            self.assertTrue(self.breaker.admit())
            self.breaker.checked(False, "nothing is listening")
        self.assertEqual(pauses, [30, 60, 120, 120])

    def test_half_open_closes_on_an_answer_and_opens_on_a_failure(self) -> None:
        started = self.clock.now
        self.fail(FAILURES_TO_OPEN)
        self.clock.now += 30
        self.breaker.admit()
        self.assertEqual(self.breaker.checked(True).state, HALF_OPEN)
        self.assertFalse(self.another().admit())
        self.fail(1)
        circuit = self.breaker.read()
        self.assertEqual((circuit.state, circuit.opened), (OPEN, 2))
        self.clock.now += 60
        self.breaker.admit()
        self.breaker.checked(True)
        self.another().worked()
        circuit = self.breaker.read()
        self.assertEqual((circuit.state, circuit.failures), (CLOSED, 0))
        self.assertEqual(circuit.last_outage_s, self.clock.now - started)
        self.fail(FAILURES_TO_OPEN)  # a new outage starts with a short pause again
        self.assertEqual(
            (self.breaker.read().retry_at or 0) - self.clock.now,
            resilience.FIRST_PAUSE_S,
        )

    def test_a_clock_that_was_wrong_cant_close_a_server_for_long(self) -> None:
        self.clock.now += 365 * 86400
        self.fail(FAILURES_TO_OPEN)
        self.clock.now -= 365 * 86400
        with self.assertRaises(CircuitOpen) as refused:
            self.breaker.admit()
        self.assertLessEqual(refused.exception.wait_s, LONGEST_PAUSE_S)

    def test_the_file_is_private_and_holds_no_more_than_it_should(self) -> None:
        self.fail(1)
        (path,) = self.folder.glob("*.json")
        self.assertEqual(path.name, "127.0.0.1-18101.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertEqual(
            set(json.loads(path.read_text())),
            {
                *("url", "state", "failures", "opened", "down_since", "failed_at"),
                *("retry_at", "error", "recovered_at", "last_outage_s"),
            },
        )

    def test_a_damaged_file_or_folder_never_stops_the_work(self) -> None:
        self.fail(1)
        (path,) = self.folder.glob("*.json")
        for text in ("", "{", "[]", '{"state": "ajar"}', '{"failures": "many"}'):
            path.write_text(text)
            self.assertFalse(self.breaker.admit(), text)
            self.assertEqual(self.breaker.read().failures, 0, text)
        nowhere = self.folder / "a-file"
        nowhere.write_text("")
        breaker = CircuitBreaker(URL, folder=nowhere, clock=self.clock)
        for _ in range(FAILURES_TO_OPEN):
            breaker.failed("down")  # kept in memory instead
        with self.assertRaises(CircuitOpen):
            breaker.admit()

    def test_reset(self) -> None:
        self.fail(FAILURES_TO_OPEN)
        self.another().reset()
        self.assertFalse(self.breaker.admit())


class PolicyTests(unittest.TestCase):
    def test_waits_grow_are_random_and_have_a_ceiling(self) -> None:
        policy = RetryPolicy()
        highest = [policy.delay(n, pick=lambda low, high: high) for n in range(1, 8)]
        self.assertEqual(highest, [0.5, 1, 2, 4, 8, 8, 8])
        self.assertEqual(policy.delay(3, pick=lambda low, high: low), 0)
        self.assertGreater(len({policy.delay(4) for _ in range(20)}), 1)

    def test_reads_have_their_own_limit_and_writes_get_all_the_time(self) -> None:
        def limit(tool: str, read_only: bool, longest: float) -> float:
            return answer_limit(tool, read_only=read_only, longest_s=longest)

        self.assertEqual(limit("get_pipeline_status", True, 120), 60)
        self.assertEqual(limit("get_ci_metrics", True, 120), 120)
        self.assertEqual(limit("check_drift", True, 400), 400)
        self.assertEqual(limit("get_pipeline_status", True, 20), 20)
        self.assertEqual(limit("deploy_application", False, 120), 120)

    def test_the_slow_reads_exist(self) -> None:
        names = set()
        for file in (REPO_ROOT / "ops" / "servers").glob("*/server.py"):
            for node in ast.walk(ast.parse(file.read_text())):
                if isinstance(node, ast.AsyncFunctionDef):
                    names.add(node.name)
        self.assertLessEqual(set(resilience.SLOW_READS_S), names)

    def test_server_names(self) -> None:
        self.assertEqual(server_name(URL), "cicd")
        self.assertEqual(server_name("http://127.0.0.1:9/mcp"), "127.0.0.1:9")

    def test_only_a_failed_job_without_its_server_exits_75(self) -> None:
        with mock.patch.dict(resilience._unavailable, clear=True):
            self.assertEqual((exit_code(0), exit_code(1), exit_code(2)), (0, 1, 2))
            resilience.note_unavailable(URL, "down")
            self.assertEqual((exit_code(0), exit_code(1), exit_code(2)), (0, 75, 75))
            resilience.note_available(URL)
            self.assertEqual(exit_code(1), 1)


class Faults(httpx2.AsyncBaseTransport):
    """The toy server's app, with failures on demand: each request of a method
    takes the next fault in that method's list."""

    def __init__(self, app: Any, **faults: list[Any]) -> None:
        self.inner = httpx2.ASGITransport(app=app)
        self.faults = {name.replace("_", "/"): list(f) for name, f in faults.items()}
        self.seen: list[str] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        method = (
            json.loads(request.content).get("method", "?")
            if request.content
            else request.url.path
        )
        self.seen.append(method)
        queue = self.faults.get(method) or []
        fault = queue.pop(0) if queue else None
        if isinstance(fault, int):
            return httpx2.Response(fault, text="broken", request=request)
        if isinstance(fault, type):
            raise fault("made up by the test", request=request)
        response = await self.inner.handle_async_request(request)
        if fault == "answer lost":
            await response.aread()
            raise httpx2.ReadError("connection reset", request=request)
        return response


REFUSED = httpx2.ConnectError


class SessionTests(unittest.IsolatedAsyncioTestCase):
    """The session against the toy server in this process, with made-up faults."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lines = Path(tmp.name) / "lines"
        logs = mock.patch.object(resilience, "logger")
        logs.start()
        self.addCleanup(logs.stop)

    def written(self) -> int:
        return len(self.lines.read_text().splitlines()) if self.lines.exists() else 0

    async def use(self, job: Any, **faults: list[Any]) -> tuple[Any, Faults]:
        """The job's result, or its SessionError (which the app's own task
        group would wrap if it went further)."""
        async with running_app(build(self.lines)) as app:
            transport = Faults(app, **faults)
            try:
                async with McpSession(
                    URL,
                    "key",
                    identity="toy-agent",
                    correlation_id="toy-12345678",
                    transport=transport,
                ) as session:
                    return await job(session), transport
            except SessionError as err:
                return err, transport

    async def refusal(self, job: Any, **faults: list[Any]) -> SessionError:
        error, _ = await self.use(job, **faults)
        self.assertIsInstance(error, SessionError)
        return error

    async def test_a_read_is_repeated_whatever_went_wrong(self) -> None:
        async def read(session: McpSession) -> Any:
            return await session.call("read_lines", {})

        for fault in (REFUSED, httpx2.ReadError, httpx2.ReadTimeout, 503):
            with self.subTest(fault=fault):
                outcome, transport = await self.use(read, tools_call=[fault, fault])
                self.assertTrue(outcome.ok, outcome)
                self.assertEqual(transport.seen.count("tools/call"), 3)

    async def test_a_lost_connection_doesnt_cancel_the_job(self) -> None:
        """What happened before item 16a: the library cancelled the agent."""

        async def job(session: McpSession) -> str:
            try:
                await session.call("add_line", {})
            except SessionError as err:
                after = await session.call("read_lines", {})
                return f"{err.code}, then read {after.data['lines']}"
            return "no error"

        outcome, _ = await self.use(job, tools_call=["answer lost"])
        self.assertEqual(outcome, "CONNECTION_LOST, then read 1")

    async def test_a_write_whose_answer_was_lost_isnt_repeated(self) -> None:
        async def write(session: McpSession) -> Any:
            return await session.call("add_line", {})

        for fault in ("answer lost", 502):
            with self.subTest(fault=fault):
                self.lines.unlink(missing_ok=True)
                error = await self.refusal(write, tools_call=[fault])
                self.assertTrue(error.outage and error.reached)
                self.assertIn("add_line may have run: check before", error.message)
                self.assertEqual(self.written(), 1 if fault == "answer lost" else 0)

    async def test_a_write_that_never_arrived_is_repeated_and_runs_once(self) -> None:
        async def write(session: McpSession) -> Any:
            return await session.call("add_line", {})

        outcome, transport = await self.use(write, tools_call=[REFUSED, REFUSED])
        self.assertEqual(outcome.data, {"lines": 1})
        self.assertEqual(transport.seen.count("tools/call"), 3)
        self.assertEqual(self.written(), 1)

    async def test_the_tools_are_listed_before_a_call_on_a_new_connection(
        self,
    ) -> None:
        """Otherwise the library lists them after the call, and a refused
        connection there would look like a write that never arrived."""

        async def job(session: McpSession) -> Any:
            await session.call("read_lines", {})  # fails once: new connection
            return await session.call("add_line", {})

        outcome, transport = await self.use(job, tools_call=[httpx2.ReadError])
        self.assertTrue(outcome.ok)
        calls = [m for m in transport.seen if m.startswith("tools/")]
        self.assertEqual(
            calls,
            ["tools/list", "tools/call", "tools/list", "tools/call", "tools/call"],
        )

    async def test_a_server_that_stays_away_opens_the_circuit(self) -> None:
        async def job(session: McpSession) -> list[str]:
            codes = []
            for _ in range(2):
                try:
                    await session.call("read_lines", {})
                except SessionError as err:
                    codes.append(err.code)
            return codes

        codes, transport = await self.use(job, tools_call=[REFUSED] * 20)
        self.assertEqual(codes, ["SERVER_DOWN", "SERVER_UNAVAILABLE"])
        self.assertEqual(transport.seen.count("tools/call"), FAILURES_TO_OPEN)

    async def test_a_rejected_key_isnt_an_outage(self) -> None:
        async def nothing(session: McpSession) -> None:
            return None

        faults = {"server_discover": [401] * 9, "initialize": [401] * 9}
        error = await self.refusal(nothing, **faults)
        self.assertEqual((error.code, error.outage), ("AGENT_KEY_REJECTED", False))

    async def test_an_unknown_tool_is_refused_not_repeated(self) -> None:
        async def job(session: McpSession) -> Any:
            return await session.call("drop_tables", {})

        outcome, transport = await self.use(job)
        self.assertFalse(outcome.ok)
        self.assertEqual(transport.seen.count("tools/call"), 1)

    async def test_github_failing_behind_the_server(self) -> None:
        """A tool's own error: a read is tried again, unless GitHub asks for a
        long wait; the circuit stays closed, because this server works."""
        from ops.agents import mcp

        def answer(code: str, **more: Any) -> mcp.ToolOutcome:
            return mcp.ToolOutcome(False, {"code": code, "retry_safe": True, **more})

        good = mcp.ToolOutcome(True, {"lines": 0})
        cases = (
            ("read_lines", [answer("UPSTREAM_UNAVAILABLE"), good], 2, True),
            (
                "read_lines",
                [answer("UPSTREAM_RATE_LIMITED", retry_after_s=1800)],
                1,
                False,
            ),
            ("read_lines", [answer("NOT_FOUND")], 1, False),
            ("add_line", [answer("UPSTREAM_UNAVAILABLE")], 1, False),
            ("read_lines", [answer("UPSTREAM_UNAVAILABLE")] * 4, 4, False),
        )
        for tool, answers, calls, ok in cases:
            with self.subTest(tool=tool, answers=len(answers), first=answers[0].data):

                async def job(session: McpSession) -> Any:
                    outcome = await session.call(tool, {})
                    return outcome, session._breaker.read().failures

                with mock.patch.object(mcp, "_outcome", side_effect=answers) as got:
                    (outcome, failures), _ = await self.use(job)
                self.assertEqual((got.call_count, outcome.ok), (calls, ok))
                self.assertEqual(failures, 0)

    async def test_the_model_works_on_without_one_server(self) -> None:
        from decimal import Decimal

        from ops.agents.model import ModelClient, function_tool
        from ops.tests.test_agents import TERRA, FakeModel, model_turn

        answer_tool = function_tool(
            "report",
            "answer",
            {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            strict=True,
        )
        model = FakeModel(
            model_turn("r1", call=("read_lines", {})),
            model_turn("r2", call=("report", {"text": "the server is gone"})),
        )
        ledger = SpendLedger(self.lines.parent / "spend.jsonl", Decimal("3"))

        async def job(session: McpSession) -> Any:
            return await run_tool_loop(
                model=ModelClient(
                    "gpt-6.1-terra",
                    "sk-test",
                    url="https://api.openai.com/v1",
                    reasoning_effort="low",
                    max_output_tokens=500,
                    transport=httpx2.MockTransport(model),
                ),
                prices=TERRA,
                ledger=ledger,
                session=session,
                instructions="",
                prompt="how many lines?",
                allowed_tools={"read_lines"},
                answer_tool=answer_tool,
                limits=Limits(max_steps=4, run_cap=Decimal("0.5")),
            )

        result, _ = await self.use(job, tools_call=[REFUSED] * 20)
        self.assertEqual(result.stopped, "answered", result.detail)
        told = json.dumps(model.requests[-1])
        self.assertIn("SERVER_DOWN", told)
        self.assertIn("say what's missing", told)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class RealServerTests(unittest.IsolatedAsyncioTestCase):
    """The same, with a server process that is really killed and started again."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.lines = self.tmp / "lines"
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.process: subprocess.Popen[bytes] | None = None
        self.addCleanup(self.stop)
        logs = mock.patch.object(resilience, "logger")
        logs.start()
        self.addCleanup(logs.stop)

    def launch(self) -> None:
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ops.tests.toy_server",
                str(self.port),
                str(self.lines),
            ],
            cwd=REPO_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    async def start(self) -> None:
        self.launch()
        async with health_client() as http:
            for _ in range(200):
                if (await check_health(self.url, http)).ok:
                    return
                await asyncio.sleep(0.05)
        self.fail("the toy server didn't start")

    def stop(self) -> None:
        if self.process is not None:
            self.process.kill()
            self.process.wait()
            self.process = None

    def session(self, **options: Any) -> McpSession:
        return McpSession(
            self.url,
            "key",
            identity="toy-agent",
            correlation_id="toy-12345678",
            breaker=CircuitBreaker(self.url, folder=self.tmp / "connections"),
            **options,
        )

    async def test_a_restart_in_the_middle_of_a_job(self) -> None:
        await self.start()
        patient = RetryPolicy(attempts=40, base_s=0.2, cap_s=0.2)
        with mock.patch.object(resilience, "FAILURES_TO_OPEN", 100):
            async with self.session(retry=patient) as session:
                self.assertTrue((await session.call("read_lines", {})).ok)
                self.stop()
                self.launch()  # comes up while the next calls are waiting
                wrote = await session.call("add_line", {})
                self.assertEqual(wrote.data, {"lines": 1})
                read = await session.call("read_lines", {})
                self.assertEqual(read.data, {"lines": 1})

    async def test_a_server_that_dies_while_writing(self) -> None:
        await self.start()
        async with self.session() as session:
            with self.assertRaises(SessionError) as lost:
                await session.call("add_line", {"then_die": True})
            self.assertEqual(lost.exception.code, "CONNECTION_LOST")
            self.assertIn("may have run", lost.exception.message)
            self.assertEqual(self.lines.read_text(), "line\n")
            self.stop()
            await self.start()
            # The same session goes on, and sees that the write did run.
            self.assertEqual((await session.call("read_lines", {})).data, {"lines": 1})

    async def test_an_answer_that_takes_too_long(self) -> None:
        await self.start()
        async with self.session(read_timeout_s=0.5) as session:
            started = time.monotonic()
            with self.assertRaises(SessionError) as late:
                await session.call("slow_read", {"seconds": 20})
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual(late.exception.code, "SERVER_TIMEOUT")
            self.assertTrue((await session.call("read_lines", {})).ok)

    async def test_the_circuit_opens_is_checked_and_closes(self) -> None:
        breaker = CircuitBreaker(self.url, folder=self.tmp / "connections")
        quick = RetryPolicy(base_s=0.01)
        with self.assertRaises(SessionError) as down:
            async with self.session(retry=quick):
                pass
        self.assertEqual(down.exception.code, "SERVER_DOWN")
        self.assertEqual(breaker.read().state, OPEN)
        await self.start()
        with self.assertRaises(SessionError) as paused:  # another job, at once
            async with self.session(retry=quick):
                pass
        self.assertEqual(paused.exception.code, "SERVER_UNAVAILABLE")
        self.assertRegex(paused.exception.message, r"Next check in (30|2\d) s")
        (path,) = (self.tmp / "connections").glob("*.json")
        data = json.loads(path.read_text())
        path.write_text(json.dumps(data | {"retry_at": time.time() - 1}))
        async with self.session(retry=quick) as session:
            self.assertTrue((await session.call("read_lines", {})).ok)
        self.assertEqual(breaker.read().state, CLOSED)
        self.assertIsNotNone(breaker.read().recovered_at)

    async def test_the_health_command(self) -> None:
        folder = self.tmp / "connections"
        env = self.tmp / "agent.env"
        env.write_text(
            "".join(f"LM_OPS_{n.upper()}_URL={self.url}\n" for n in health.DEFAULT_URLS)
        )
        where = {"LM_OPS_CONNECTIONS_DIR": str(folder)}

        async def look(*options: str) -> tuple[int, str]:
            out = io.StringIO()
            with mock.patch.dict(os.environ, where), redirect_stdout(out):
                code = await asyncio.to_thread(
                    health.main, ["--env-file", str(env), *options]
                )
            return code, out.getvalue()

        code, text = await look()
        self.assertEqual(code, 1)
        self.assertIn("NO: nothing is listening", text)
        self.assertEqual(list(folder.glob("*.json")), [])  # looking changes nothing
        breaker = CircuitBreaker(self.url, folder=folder)
        for _ in range(FAILURES_TO_OPEN):
            breaker.failed("nothing is listening")
        await self.start()
        code, text = await look()
        self.assertEqual(code, 1)  # it answers, but calls are still refused
        self.assertIn("OPEN", text)
        self.assertIn("calls are refused at once (nothing is listening)", text)
        self.assertEqual((await look("--reset", "cicd"))[0], 0)
        code, text = await look("--json")
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(text)), 5)


class ManualTests(unittest.TestCase):
    def test_work_by_hand_is_recorded_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "events.env"
            env.write_text(f"LM_OPS_AUDIT_DIR={tmp}/audit\n")
            args = ["--env-file", str(env), "manual", "--server", "containers"]
            token = "ghp_" + "a1B2" * 9
            out = io.StringIO()
            with redirect_stdout(out):
                code = events_cli.main(
                    [*args, "--did", f"docker restart, {token}", "--why", "server down"]
                )
            self.assertEqual(code, 0, out.getvalue())
            (line,) = (Path(tmp) / "audit" / "manual.jsonl").read_text().splitlines()
            entry = json.loads(line)
            self.assertEqual(
                (entry["event"], entry["server"], entry["why"]),
                ("manual_action", "containers", "server down"),
            )
            self.assertTrue(entry["identity"])
            self.assertNotIn(token, line + out.getvalue())
            with mock.patch("sys.stderr", io.StringIO()):
                code = events_cli.main([*args, "--did", " ", "--why", "server down"])
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
