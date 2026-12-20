"""get_ci_metrics (item 11b): CI statistics from GitHub's run history."""

from __future__ import annotations

import re
import unittest
from datetime import datetime, timezone
from typing import Any
from unittest.mock import patch

import httpx2
from mcp import Client

from ops.common.cache import TTLCache
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.registry import RegistryClient
from ops.servers.cicd import service as service_module
from ops.servers.cicd.server import build_server
from ops.servers.cicd.service import CicdService
from ops.tests.support import REPO, Clock

API = f"/repos/{REPO}"
NOW = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc).timestamp()
HOUR = 3600.0
DAY = 24 * HOUR


def iso(timestamp: float) -> str:
    return (
        datetime.fromtimestamp(timestamp, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def run(
    run_id: int,
    *,
    branch: str = "master",
    conclusion: str = "success",
    age_h: float = 1.0,
    duration_s: int = 120,
    attempt: int = 1,
) -> dict[str, Any]:
    created = NOW - age_h * HOUR
    return {
        "id": run_id,
        "run_number": run_id,
        "run_attempt": attempt,
        "head_branch": branch,
        "event": "push" if branch == "master" else "pull_request",
        "status": "completed",
        "conclusion": conclusion,
        "created_at": iso(created),
        "run_started_at": iso(created),
        "updated_at": iso(created + duration_s),
        "head_sha": f"{run_id:040x}",
        "head_commit": {"timestamp": iso(created - 30)},
    }


def job(
    name: str,
    created: float,
    *,
    queued_s: int = 5,
    duration_s: int = 60,
    conclusion: str = "success",
) -> dict[str, Any]:
    return {
        "name": name,
        "conclusion": conclusion,
        "created_at": iso(created),
        "started_at": iso(created + queued_s),
        "completed_at": iso(created + queued_s + duration_s),
    }


class HistoryGitHub:
    """GitHub's run history API, for runs the test makes up."""

    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []
        self.jobs: dict[int, list[dict[str, Any]]] = {}
        self.attempts: dict[tuple[int, int], dict[str, Any]] = {}
        self.requests: list[httpx2.Request] = []

    def paths(self, pattern: str) -> list[str]:
        return [r.url.path for r in self.requests if re.search(pattern, r.url.path)]

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path, params = request.url.path, request.url.params
        if path == f"{API}/actions/workflows/ci.yml/runs":
            assert params["status"] == "completed"
            assert params["exclude_pull_requests"] == "true"
            since = params["created"].removeprefix(">=")
            runs = [r for r in self.runs if r["created_at"] >= since]
            if "branch" in params:
                runs = [r for r in runs if r["head_branch"] == params["branch"]]
            runs.sort(key=lambda r: r["created_at"], reverse=True)
            size, page = int(params["per_page"]), int(params["page"])
            batch = runs[(page - 1) * size : page * size]
            return httpx2.Response(
                200, json={"total_count": len(runs), "workflow_runs": batch}
            )
        if match := re.fullmatch(rf"{API}/actions/runs/(\d+)/attempts/(\d+)", path):
            attempt = self.attempts.get((int(match[1]), int(match[2])))
            if attempt is None:
                return httpx2.Response(404, json={"message": "Not Found"})
            return httpx2.Response(200, json=attempt)
        if match := re.fullmatch(rf"{API}/actions/runs/(\d+)/jobs", path):
            assert params["filter"] == "latest"
            if int(match[1]) not in self.jobs:
                return httpx2.Response(404, json={"message": "Not Found"})
            return httpx2.Response(200, json={"jobs": self.jobs[int(match[1])]})
        return httpx2.Response(404, json={"message": "Not Found"})


class CiMetricsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.github = HistoryGitHub()
        self.clock = Clock(NOW)
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(self.github))
        self.service = CicdService(
            GitHubClient(REPO, StaticTokenAuth("test-token"), http=http),
            RegistryClient("cmalili", http=http, clock=self.clock),
            default_branch="master",
            images=["loan-manager-backend"],
            cache=TTLCache(clock=self.clock),
            clock=self.clock,
        )

    async def asyncTearDown(self) -> None:
        await self.service.github.aclose()

    def window(self, metrics: Any, window: str, branch: str) -> Any:
        return next(
            w for w in metrics.windows if w.window == window and w.branch == branch
        )

    async def test_windows_count_by_branch_and_leave_out_test_branches(self) -> None:
        self.github.runs = [
            run(1, age_h=2, duration_s=100),
            run(2, age_h=20, duration_s=200),
            run(3, age_h=30, duration_s=300),
            run(4, age_h=40, duration_s=400),
            run(5, age_h=50, conclusion="failure", duration_s=50),
            run(6, age_h=8 * 24, duration_s=150),  # the week before
            run(7, age_h=9 * 24, duration_s=250),
            run(8, branch="feat/a", age_h=3),
            run(9, branch="feat/a", age_h=4, conclusion="failure"),
            run(10, branch="feat/b", age_h=5, conclusion="cancelled"),
            run(11, branch="test/ci-lint", age_h=6, conclusion="failure"),
            run(12, age_h=15 * 24),  # older than 14 days: master history only
        ]
        metrics = await self.service.ci_metrics(workflow="ci.yml")

        master = self.window(metrics, "7d", "master")
        self.assertEqual((master.succeeded, master.failed, master.cancelled), (4, 1, 0))
        self.assertEqual(master.success_ratio, 0.8)
        # Nearest rank: [50, 100, 200, 300, 400] -> p50 200, p95 400.
        self.assertEqual((master.duration_p50_s, master.duration_p95_s), (200.0, 400.0))
        before = self.window(metrics, "prev_7d", "master")
        self.assertEqual(
            (before.succeeded, before.failed, before.success_ratio), (2, 0, 1.0)
        )
        branches = self.window(metrics, "7d", "branches")
        self.assertEqual(
            (branches.succeeded, branches.failed, branches.cancelled), (1, 1, 1)
        )
        self.assertEqual(branches.success_ratio, 0.5)
        empty = self.window(metrics, "prev_7d", "branches")
        self.assertIsNone(empty.success_ratio)
        self.assertIsNone(empty.duration_p95_s)
        self.assertEqual(metrics.excluded_runs, 1)
        self.assertEqual(metrics.runs_examined, 11)
        self.assertEqual(metrics.attempts_counted, 9)
        self.assertFalse(metrics.truncated)
        self.assertIn("is green", metrics.summary)
        self.assertIn("master 4 of 5 passed (80%)", metrics.summary)
        self.assertIn("1 run(s) on test/ branches left out", metrics.summary)
        self.assertEqual([r.id for r in metrics.master_runs], [1, 2, 3, 4, 5, 6, 7, 12])
        self.assertEqual(metrics.master_runs[0].committed_at, iso(NOW - 2 * HOUR - 30))

    async def test_every_attempt_of_a_rerun_counts(self) -> None:
        rerun = run(1, attempt=2, age_h=2, duration_s=90)
        first = {
            **run(1, conclusion="failure", age_h=2, duration_s=40),
            "run_attempt": 1,
        }
        self.github.runs = [rerun]
        self.github.attempts[(1, 1)] = first
        metrics = await self.service.ci_metrics(workflow="ci.yml")
        master = self.window(metrics, "7d", "master")
        self.assertEqual((master.succeeded, master.failed), (1, 1))
        self.assertEqual(metrics.attempts_counted, 2)
        self.assertEqual(master.duration_p50_s, 40.0)

        # Finished attempts are cached: a second call doesn't ask again.
        self.clock.now += 300
        await self.service.ci_metrics(workflow="ci.yml")
        self.assertEqual(len(self.github.paths(r"/attempts/")), 1)

    async def test_master_turns_red_at_the_first_failure_after_a_success(self) -> None:
        newest = run(1, conclusion="failure", age_h=1)
        older = run(2, conclusion="failure", age_h=3)
        self.github.runs = [
            run(0, conclusion="cancelled", age_h=0.5),  # ignored
            newest,
            older,
            run(3, age_h=5),
        ]
        metrics = await self.service.ci_metrics(workflow="ci.yml")
        self.assertTrue(metrics.master.red)
        self.assertEqual(metrics.master.red_since, older["updated_at"])
        self.assertTrue(metrics.master.red_since_exact)
        self.assertEqual(metrics.master.last_success_at, run(3, age_h=5)["updated_at"])
        self.assertEqual(metrics.master.latest_run.id, 1)
        self.assertIn("is RED, for 3.0 h", metrics.summary)

    async def test_red_without_a_success_in_30_days_is_a_lower_bound(self) -> None:
        self.github.runs = [
            run(1, conclusion="failure"),
            run(2, conclusion="timed_out"),
        ]
        metrics = await self.service.ci_metrics(workflow="ci.yml")
        self.assertTrue(metrics.master.red)
        self.assertFalse(metrics.master.red_since_exact)
        self.assertIsNone(metrics.master.last_success_at)
        self.assertIn("(at least)", metrics.summary)

    async def test_no_runs(self) -> None:
        metrics = await self.service.ci_metrics(workflow="ci.yml")
        self.assertIsNone(metrics.master.red)
        self.assertIsNone(metrics.master.latest_run)
        self.assertEqual(metrics.queue.jobs, 0)
        self.assertIn("no finished runs", metrics.summary)

    async def test_queue_and_job_times_come_from_the_week_s_newest_runs(self) -> None:
        recent = run(1, age_h=2)
        old = run(2, age_h=8 * 24)
        self.github.runs = [recent, old]
        created = NOW - 2 * HOUR + 20
        self.github.jobs[1] = [
            job("Backend", created, queued_s=4, duration_s=30),
            job("Frontend", created, queued_s=10, duration_s=50),
            job(
                "Images", created + 60, queued_s=6, duration_s=70, conclusion="failure"
            ),
            job("Skipped", created, conclusion="skipped"),
        ]
        self.github.jobs[2] = [job("Backend", created - 8 * DAY, queued_s=999)]
        metrics = await self.service.ci_metrics(workflow="ci.yml")
        self.assertEqual(metrics.queue.jobs, 3)
        self.assertEqual((metrics.queue.p50_s, metrics.queue.p95_s), (6.0, 10.0))
        jobs = {j.name: j for j in metrics.jobs}
        self.assertEqual(set(jobs), {"Backend", "Frontend", "Images"})
        self.assertEqual((jobs["Images"].succeeded, jobs["Images"].failed), (0, 1))
        self.assertEqual(jobs["Frontend"].duration_p95_s, 50.0)
        # Only the last 7 days' runs have their jobs read, once.
        self.assertEqual(self.github.paths(r"/jobs$"), [f"{API}/actions/runs/1/jobs"])
        self.clock.now += 300
        await self.service.ci_metrics(workflow="ci.yml")
        self.assertEqual(len(self.github.paths(r"/jobs$")), 1)

    async def test_missing_job_lists_are_counted_not_fatal(self) -> None:
        self.github.runs = [run(1, age_h=2), run(2, age_h=3)]
        self.github.jobs[1] = [job("Backend", NOW - 2 * HOUR)]
        metrics = await self.service.ci_metrics(workflow="ci.yml")
        self.assertEqual(metrics.missing_details, 1)
        self.assertEqual(metrics.queue.jobs, 1)

    async def test_more_runs_than_it_reads_is_reported(self) -> None:
        self.github.runs = [run(i, age_h=i) for i in range(1, 6)]
        with (
            patch.object(service_module, "HISTORY_PAGE", 2),
            patch.object(service_module, "METRICS_PAGES", 2),
        ):
            metrics = await self.service.ci_metrics(workflow="ci.yml")
        self.assertTrue(metrics.truncated)
        self.assertEqual(metrics.runs_examined, 4)
        self.assertIn("counts are partial", metrics.summary)


class CiMetricsToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_tool_returns_structured_metrics(self) -> None:
        github = HistoryGitHub()
        github.runs = [run(1, age_h=2), run(2, branch="feat/x", conclusion="failure")]
        clock = Clock(NOW)
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(github))
        service = CicdService(
            GitHubClient(REPO, StaticTokenAuth("test-token"), http=http),
            RegistryClient("cmalili", http=http, clock=clock),
            default_branch="master",
            images=["loan-manager-backend"],
            cache=TTLCache(clock=clock),
            clock=clock,
        )
        async with Client(build_server(service)) as client:
            result = await client.call_tool("get_ci_metrics", {})
            self.assertFalse(result.is_error, result.content)
            data = result.structured_content
            refused = await client.call_tool("get_ci_metrics", {"workflow": "../x"})
            self.assertTrue(refused.is_error)
        await service.github.aclose()
        self.assertEqual(data["workflow"], "ci.yml")
        self.assertFalse(data["master"]["red"])
        self.assertEqual(len(data["windows"]), 4)
        self.assertEqual(data["freshness"]["source"], "live")


if __name__ == "__main__":
    unittest.main()
