"""The metrics exporter (item 11b): text files for node_exporter's textfile collector."""

from __future__ import annotations

import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2

from ops.agents.config import AgentSettings
from ops.agents.mcp import SessionError
from ops.agents.spend import Prices
from ops.common import deployments
from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.cache import TTLCache
from ops.common.deployments import Deployment
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.common.registry import RegistryClient
from ops.common.store import StoreError
from ops.metrics.exporter import (
    CI_FILE,
    DELIVERY_FILE,
    ci_metrics,
    delivery_metrics,
    export,
    fetch_ci_metrics,
)
from ops.metrics.textfile import Metric, render, write_atomic
from ops.servers.cicd.approvals import ApprovalService
from ops.servers.cicd.server import build_server as build_cicd
from ops.servers.cicd.service import CicdService
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import POLICY_FILE, REPO, Clock, running_app, write_identities
from ops.tests.test_ci_metrics import HistoryGitHub, job, run

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)


def at(hours_ago: float) -> datetime:
    return NOW - timedelta(hours=hours_ago)


def stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def deployment(
    deployment_id: int,
    *,
    sha: str,
    status: str = "succeeded",
    kind: str = "deploy",
    finished_h: float | None = 1.0,
    switch_to_revert_s: int | None = None,
) -> Deployment:
    finished = at(finished_h) if finished_h is not None else None
    steps: list[dict[str, Any]] = []
    if switch_to_revert_s is not None and finished is not None:
        switched = finished - timedelta(seconds=switch_to_revert_s)
        steps = [
            {"name": "switch", "finished_at": stamp(switched)},
            {"name": "revert", "finished_at": stamp(finished)},
        ]
    return Deployment(
        id=deployment_id,
        kind=kind,
        sha=sha,
        previous_sha=None,
        status=status,
        requested_by="deployment-agent-staging",
        correlation_id=None,
        approval_run_id=None,
        error=None,
        created_at=(finished or NOW) - timedelta(minutes=2),
        finished_at=finished,
        steps=steps,
    )


def samples(
    metrics: list[Metric], name: str
) -> dict[tuple[tuple[str, str], ...], float]:
    [metric] = [m for m in metrics if m.name == name]
    return {tuple(sorted(labels.items())): value for labels, value in metric.samples}


def answer(**overrides: Any) -> dict[str, Any]:
    """A get_ci_metrics answer."""
    data: dict[str, Any] = {
        "workflow": "ci.yml",
        "summary": "CI (ci.yml) on master is green.",
        "master": {
            "red": False,
            "red_since": None,
            "red_since_exact": True,
            "last_success_at": "2026-12-20T17:00:00Z",
            "latest_run": None,
        },
        "windows": [
            {
                "window": window,
                "branch": branch,
                "succeeded": 9,
                "failed": 1,
                "cancelled": 0,
                "success_ratio": 0.9,
                "duration_p50_s": 120.0,
                "duration_p95_s": 300.0,
            }
            for window in ("7d", "prev_7d")
            for branch in ("master", "branches")
        ],
        "queue": {"window": "7d", "jobs": 12, "p50_s": 5.0, "p95_s": 20.0},
        "jobs": [
            {
                "name": 'Backend "lint"',
                "succeeded": 4,
                "failed": 1,
                "duration_p50_s": 30.0,
                "duration_p95_s": 45.0,
            }
        ],
        "master_runs": [],
        "excluded_runs": 3,
        "truncated": False,
        "freshness": {"source": "live", "as_of": "2026-12-20T18:00:00Z", "age_s": 0},
    }
    data.update(overrides)
    return data


class TextfileTests(unittest.TestCase):
    def test_render_writes_help_type_and_escaped_labels(self) -> None:
        metric = Metric("lmops_x", "Help with a \\ backslash\nand a line break")
        metric.add(3, ci_job='a "quoted"\\name\n')
        metric.add(0.25, ci_job="b")
        metric.add(None, ci_job="skipped")
        empty = Metric("lmops_empty", "nothing")
        text = render([metric, empty])
        self.assertEqual(
            text,
            "# HELP lmops_x Help with a \\\\ backslash and a line break\n"
            "# TYPE lmops_x gauge\n"
            'lmops_x{ci_job="a \\"quoted\\"\\\\name\\n"} 3\n'
            'lmops_x{ci_job="b"} 0.25\n',
        )

    def test_render_refuses_what_node_exporter_would_reject(self) -> None:
        twice = Metric("lmops_x", "h")
        twice.add(1, a="1")
        twice.add(2, a="1")
        bad_label = Metric("lmops_x", "h")
        bad_label.add(1, **{"__name__": "x"})
        target_label = Metric("lmops_x", "h")
        target_label.add(1, job="Backend")  # Prometheus owns job and instance
        for metric in (
            twice,
            bad_label,
            target_label,
            Metric("1bad", "h", [({}, 1.0)]),
        ):
            with self.subTest(metric.name), self.assertRaises(ValueError):
                render([metric])

    def test_write_atomic_replaces_an_owner_only_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "metrics"
            write_atomic(folder, "ci.prom", "a 1\n")
            target = write_atomic(folder, "ci.prom", "a 2\n")
            self.assertEqual(target.read_text(), "a 2\n")
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["ci.prom"])
            with self.assertRaises(ValueError):
                write_atomic(folder, "../x.prom", "")


class CiFileTests(unittest.TestCase):
    def test_gauges_from_the_tool_s_answer(self) -> None:
        metrics = ci_metrics(answer())
        runs = samples(metrics, "lmops_ci_runs")
        key = (
            ("branch", "master"),
            ("result", "failure"),
            ("window", "7d"),
            ("workflow", "ci.yml"),
        )
        self.assertEqual(runs[key], 1)
        self.assertEqual(len(runs), 12)  # 2 windows x 2 branch classes x 3 results
        self.assertEqual(
            samples(metrics, "lmops_ci_master_red"), {(("workflow", "ci.yml"),): 0}
        )
        self.assertEqual(
            samples(metrics, "lmops_ci_master_last_success_timestamp_seconds"),
            {
                (("workflow", "ci.yml"),): datetime(
                    2026, 12, 20, 17, tzinfo=timezone.utc
                ).timestamp()
            },
        )
        # Green: no red-since series, so the MasterRed rule has nothing to match.
        self.assertNotIn("lmops_ci_master_red_since_timestamp_seconds", render(metrics))
        self.assertIn('ci_job="Backend \\"lint\\""', render(metrics))

    def test_red_since_only_while_red(self) -> None:
        red = answer(
            master={
                "red": True,
                "red_since": "2026-12-20T15:00:00Z",
                "red_since_exact": True,
                "last_success_at": None,
                "latest_run": None,
            }
        )
        metrics = ci_metrics(red)
        self.assertEqual(
            samples(metrics, "lmops_ci_master_red_since_timestamp_seconds"),
            {
                (("workflow", "ci.yml"),): datetime(
                    2026, 12, 20, 15, tzinfo=timezone.utc
                ).timestamp()
            },
        )
        self.assertNotIn(
            "lmops_ci_master_last_success_timestamp_seconds", render(metrics)
        )


class DeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.master_runs = [
            # A: committed 5 h ago, CI passed 4.5 h ago; deployed 4 h ago.
            {
                "sha": "a" * 40,
                "committed_at": stamp(at(5)),
                "created_at": stamp(at(5)),
                "finished_at": stamp(at(4.5)),
                "conclusion": "success",
            },
            # B: committed 3 h ago; CI failed, then passed on a later run.
            {
                "sha": "b" * 40,
                "committed_at": stamp(at(3)),
                "created_at": stamp(at(3)),
                "finished_at": stamp(at(2.9)),
                "conclusion": "failure",
            },
            {
                "sha": "b" * 40,
                "committed_at": stamp(at(3)),
                "created_at": stamp(at(2.8)),
                "finished_at": stamp(at(2.5)),
                "conclusion": "success",
            },
        ]
        self.history = [
            deployment(1, sha="a" * 40, finished_h=4),
            deployment(
                2,
                sha="c" * 40,
                status="reverted",
                finished_h=3.5,
                switch_to_revert_s=20,
            ),
            deployment(3, sha="b" * 40, finished_h=1),
            deployment(4, sha="a" * 40, kind="rollback", finished_h=0.5),
            deployment(5, sha="d" * 40, status="failed", finished_h=10 * 24),
            deployment(6, sha="e" * 40, status="running", finished_h=None),
        ]

    def test_counts_failure_ratio_lead_time_and_restore(self) -> None:
        metrics = delivery_metrics(self.history, self.master_runs, NOW.timestamp())
        counts = samples(metrics, "lmops_delivery_deployments")
        self.assertEqual(len(counts), 12)  # 2 kinds x 3 results x 2 windows
        self.assertEqual(
            counts[(("kind", "deploy"), ("status", "succeeded"), ("window", "7d"))], 2
        )
        self.assertEqual(
            counts[(("kind", "deploy"), ("status", "failed"), ("window", "7d"))], 0
        )
        self.assertEqual(
            counts[(("kind", "deploy"), ("status", "failed"), ("window", "30d"))], 1
        )
        # (1 reverted + 1 rollback) / (2 succeeded + 1 reverted)
        self.assertEqual(
            samples(metrics, "lmops_delivery_change_failure_ratio")[
                (("window", "7d"),)
            ],
            2 / 3,
        )
        lead = samples(metrics, "lmops_delivery_lead_time_seconds")
        # A: 1 h from commit to deploy; B: 2 h. Nearest rank: p50 = 1 h, p90 = 2 h.
        self.assertEqual(lead[(("quantile", "0.5"), ("window", "7d"))], 3600.0)
        self.assertEqual(lead[(("quantile", "0.9"), ("window", "7d"))], 7200.0)
        self.assertEqual(
            samples(metrics, "lmops_delivery_lead_time_deployments")[
                (("window", "7d"),)
            ],
            2,
        )
        last = samples(metrics, "lmops_delivery_last_lead_time_seconds")
        # B: committed 3 h ago, CI passed 2.5 h ago, deployed 1 h ago.
        self.assertEqual(last[(("part", "total"),)], 7200.0)
        self.assertEqual(last[(("part", "ci"),)], 1800.0)
        self.assertEqual(last[(("part", "release"),)], 5400.0)
        restore = samples(metrics, "lmops_delivery_time_to_restore_seconds")
        self.assertEqual(restore[(("quantile", "0.5"), ("window", "7d"))], 20.0)
        self.assertEqual(restore[(("quantile", "1"), ("window", "30d"))], 20.0)
        ends = samples(metrics, "lmops_delivery_last_deployment_timestamp_seconds")
        self.assertEqual(
            ends[(("kind", "rollback"), ("status", "succeeded"))], at(0.5).timestamp()
        )
        self.assertNotIn((("kind", "deploy"), ("status", "running")), ends)
        self.assertEqual(samples(metrics, "lmops_delivery_deployment_running"), {(): 1})

    def test_without_ci_data_lead_time_is_left_out(self) -> None:
        metrics = delivery_metrics(self.history, None, NOW.timestamp())
        text = render(metrics)
        self.assertNotIn("lmops_delivery_lead_time", text)
        self.assertNotIn("lmops_delivery_last_lead_time", text)
        self.assertIn("lmops_delivery_change_failure_ratio", text)

    def test_no_deploys_no_ratio(self) -> None:
        text = render(delivery_metrics([], [], NOW.timestamp()))
        self.assertNotIn("lmops_delivery_change_failure_ratio", text)
        self.assertIn(
            'lmops_delivery_deployments{kind="deploy",status="succeeded",window="7d"} 0',
            text,
        )
        self.assertIn('lmops_delivery_lead_time_deployments{window="30d"} 0', text)


class ExportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "metrics"

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def go(self, ci: Any, history: Any) -> Any:
        async def fetch_ci() -> dict[str, Any]:
            if isinstance(ci, Exception):
                raise ci
            return ci

        async def fetch_history() -> list[Deployment]:
            if isinstance(history, Exception):
                raise history
            return history

        return await export(
            directory=self.folder,
            fetch_ci=fetch_ci,
            fetch_history=fetch_history,
            cid="exporter-export-1",
            now=NOW.timestamp(),
        )

    async def test_both_files_are_written(self) -> None:
        report = await self.go(answer(), [deployment(1, sha="a" * 40)])
        self.assertEqual(report.errors, [])
        self.assertEqual(set(report.files), {CI_FILE, DELIVERY_FILE})
        self.assertIn("lmops_ci_runs{", (self.folder / CI_FILE).read_text())
        self.assertIn(
            "lmops_delivery_deployments{", (self.folder / DELIVERY_FILE).read_text()
        )
        self.assertIn("ci.prom: ", report.summary())

    async def test_a_failure_leaves_that_file_as_it_was(self) -> None:
        await self.go(answer(), [])
        before = (self.folder / CI_FILE).read_text()
        down = SessionError("UNREACHABLE", "the cicd server isn't running", "start it")
        report = await self.go(down, [deployment(1, sha="a" * 40)])
        self.assertEqual((self.folder / CI_FILE).read_text(), before)
        self.assertEqual(
            report.errors, ["CI: the cicd server isn't running; ci.prom left as it was"]
        )
        self.assertEqual(set(report.files), {DELIVERY_FILE})

        report = await self.go(answer(), StoreError("can't reach the ops store"))
        self.assertIn("deploy history: can't reach the ops store", report.errors[0])
        self.assertIn("errors:", report.summary())

    async def test_stale_github_data_is_not_written_but_commit_times_still_count(
        self,
    ) -> None:
        stale = answer(
            freshness={
                "source": "stale",
                "as_of": "2026-12-20T09:00:00Z",
                "age_s": 32400,
            },
            master_runs=[
                {
                    "sha": "a" * 40,
                    "committed_at": stamp(at(2)),
                    "created_at": stamp(at(2)),
                    "finished_at": stamp(at(1.9)),
                    "conclusion": "success",
                }
            ],
        )
        report = await self.go(stale, [deployment(1, sha="a" * 40, finished_h=1)])
        self.assertFalse((self.folder / CI_FILE).exists())
        self.assertIn("GitHub isn't answering", report.errors[0])
        self.assertIn(
            'lmops_delivery_last_lead_time_seconds{part="total"} 3600',
            (self.folder / DELIVERY_FILE).read_text(),
        )


@needs_store
class EndToEndTests(StoreTestCase):
    """The exporter's identity through the real cicd server and the ops store."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = Path(self._tmp.name)
        self.keys = write_identities(tmp, ["metrics-exporter", "event-poller"])
        policy = Policy.from_file(POLICY_FILE)
        self.github = HistoryGitHub()
        self.clock = Clock(NOW.timestamp())
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(self.github))
        self.service = CicdService(
            GitHubClient(REPO, StaticTokenAuth("test-token"), http=http),
            RegistryClient("cmalili", http=http, clock=self.clock),
            default_branch="master",
            images=["loan-manager-backend"],
            cache=TTLCache(clock=self.clock),
            clock=self.clock,
        )
        self.audit = AuditLog(tmp / "audit", "cicd")
        self.server = build_cicd(
            self.service,
            verifier=KeyVerifier(load_identities(tmp / "identities.json")),
            audit=self.audit,
            policy=lambda: policy,
            guard=WriteGuard(self.store, "cicd", lambda: policy),
            approvals=ApprovalService(
                self.service, self.store, lambda: policy, "lm-ops-cicd"
            ),
        )
        self.audit_file = tmp / "audit" / "cicd.jsonl"
        self.settings = AgentSettings(
            identity="metrics-exporter",
            key_file=tmp / "unused.key",
            cicd_url="http://127.0.0.1:18101/mcp",
            model="gpt-6.1-terra",
            reasoning_effort="low",
            openai_key_file=None,
            openai_url="https://api.openai.com/v1",
            prices=Prices(Decimal("1"), Decimal("0.05"), Decimal("5")),
            weekly_cap_usd=Decimal("3"),
            run_cap_usd=Decimal("0.5"),
            ledger_file=tmp / "spend.jsonl",
            max_steps=1,
            max_output_tokens=100,
        )
        self.folder = tmp / "metrics"

    async def asyncTearDown(self) -> None:
        self.audit.close()
        await self.service.github.aclose()
        await super().asyncTearDown()

    async def test_an_export_through_the_cicd_server_and_the_store(self) -> None:
        self.github.runs = [
            run(1, age_h=2),
            run(2, branch="feat/x", conclusion="failure", age_h=3),
        ]
        self.github.jobs[1] = [job("Backend", NOW.timestamp() - 7000)]
        self.github.jobs[2] = [
            job("Backend", NOW.timestamp() - 10000, conclusion="failure")
        ]
        found = await deployments.start(
            self.store,
            kind="deploy",
            sha=f"{1:040x}",
            previous_sha=None,
            requested_by="deployment-agent-staging",
            correlation_id=None,
            approval_run_id=None,
        )
        await deployments.finish(self.store, found, "succeeded", None)

        async with running_app(self.server) as app:
            transport = httpx2.ASGITransport(app=app)

            async def fetch_ci() -> dict[str, Any]:
                return await fetch_ci_metrics(
                    self.settings,
                    self.keys["metrics-exporter"],
                    cid="exporter-export-e2e",
                    workflow="ci.yml",
                    transport=transport,
                )

            async def fetch_history() -> list[Deployment]:
                return await deployments.since(self.store, 30)

            report = await export(
                directory=self.folder,
                fetch_ci=fetch_ci,
                fetch_history=fetch_history,
                cid="exporter-export-e2e",
            )
            # Another identity can't read the metrics: deny by default.
            with self.assertRaises(SessionError) as refused:
                await fetch_ci_metrics(
                    self.settings,
                    self.keys["event-poller"],
                    cid="poller-x",
                    workflow="ci.yml",
                    transport=transport,
                )
        self.assertEqual(report.errors, [])
        ci = (self.folder / CI_FILE).read_text()
        self.assertIn(
            'lmops_ci_runs{branch="master",result="success",window="7d",workflow="ci.yml"} 1',
            ci,
        )
        self.assertIn('lmops_ci_master_red{workflow="ci.yml"} 0', ci)
        self.assertIn(
            'lmops_ci_job_runs{ci_job="Backend",result="failure",window="7d",workflow="ci.yml"} 1',
            ci,
        )
        delivery = (self.folder / DELIVERY_FILE).read_text()
        self.assertIn(
            'lmops_delivery_deployments{kind="deploy",status="succeeded",window="7d"} 1',
            delivery,
        )
        self.assertIn("lmops_delivery_last_lead_time_seconds", delivery)
        self.assertIn(refused.exception.code, ("PERMISSION_DENIED", "NOT_FOUND"))
        lines = self.audit_file.read_text().splitlines()
        self.assertTrue(
            any(
                '"metrics-exporter"' in line and "get_ci_metrics" in line
                for line in lines
            )
        )


if __name__ == "__main__":
    unittest.main()
