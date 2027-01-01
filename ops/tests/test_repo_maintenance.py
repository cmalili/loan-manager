"""Item 14b: the agents' own Git work and the repository's health.

The deployment agent's weekly cleanup runs against the real cicd and git
servers, both on test_git_operations' GitHub, on one ops store: it asks
Christopher to approve one exact list, and deletes exactly that list once he
does. Also: the exporter's repo.prom and the monitoring agent's digest line.
"""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2

from ops.agents.config import AgentSettings
from ops.agents.deployment import handle_cleanup, main, pick_cleanup, render
from ops.agents.mcp import McpSession
from ops.agents.monitoring import _repo_line
from ops.common.approvals import Subject
from ops.common.auth import KeyVerifier, load_identities
from ops.common.cache import TTLCache
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.common.registry import RegistryClient
from ops.console.call import run
from ops.metrics.exporter import REPO_FILE, export, fetch_repo_health, repo_metrics
from ops.metrics.textfile import render as render_metrics
from ops.servers.cicd.approvals import ApprovalService
from ops.servers.cicd.server import build_server as build_cicd
from ops.servers.cicd.service import CicdService
from ops.servers.git.operations import GitOperations
from ops.servers.git.server import build_server as build_git
from ops.servers.git.service import GitService
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import POLICY_FILE, REPO, Clock, running_app, write_identities
from ops.tests.test_agents import TERRA
from ops.tests.test_git_operations import NOW, RepoGitHub

DA, OP, MA, EX = (
    "deployment-agent-staging",
    "operator-console",
    "monitoring-agent-staging",
    "metrics-exporter",
)
CICD, GIT = 18101, 18102


class Router(httpx2.AsyncBaseTransport):
    def __init__(self, apps: dict[int, Any]) -> None:
        self.transports = {
            port: httpx2.ASGITransport(app=app) for port, app in apps.items()
        }

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await self.transports[request.url.port].handle_async_request(request)


def agent_settings(tmp: Path, identity: str, key: str, **extra: Any) -> AgentSettings:
    key_file = tmp / f"{identity}.key"
    key_file.write_text(key + "\n")
    key_file.chmod(0o600)
    return AgentSettings(
        identity=identity,
        key_file=key_file,
        cicd_url=f"http://127.0.0.1:{CICD}/mcp",
        model="gpt-6.1-terra",
        reasoning_effort="low",
        openai_key_file=None,
        openai_url="https://api.openai.com/v1",
        prices=TERRA,
        weekly_cap_usd=Decimal("3"),
        run_cap_usd=Decimal("0.50"),
        ledger_file=tmp / "spend.jsonl",
        max_steps=4,
        max_output_tokens=2000,
        **extra,
    )


@needs_store
class CleanupTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = self.tmp = Path(self._tmp.name)
        self.keys = write_identities(tmp, [DA, OP, MA, EX])
        self.clock = Clock(NOW)
        self.github = g = RepoGitHub(self.clock)
        self.policy = policy = Policy.from_file(POLICY_FILE)
        verifier = KeyVerifier(load_identities(tmp / "identities.json"))
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(g))
        client = GitHubClient(REPO, StaticTokenAuth("test-token"), http=http)
        self.git_service = GitService(
            client,
            default_branch="master",
            cache=TTLCache(clock=self.clock),
            clock=self.clock,
        )
        self.git = build_git(
            self.git_service,
            operations=GitOperations(
                self.git_service, store=self.store, clock=self.clock
            ),
            verifier=verifier,
            policy=lambda: policy,
            guard=WriteGuard(self.store, "git", lambda: policy),
        )
        cicd_service = CicdService(
            client,
            RegistryClient("cmalili", http=http, clock=self.clock),
            default_branch="master",
            images=[],
            cache=TTLCache(clock=self.clock),
            clock=self.clock,
        )
        self.cicd = build_cicd(
            cicd_service,
            verifier=verifier,
            policy=lambda: policy,
            guard=WriteGuard(self.store, "cicd", lambda: policy),
            approvals=ApprovalService(
                cicd_service, self.store, lambda: policy, "lm-ops-cicd"
            ),
        )
        self.settings = agent_settings(
            tmp, DA, self.keys[DA], cleanup_keep=("test/keep-*",)
        )
        # The repository: a merged branch, two demos (one kept by the
        # setting), a quiet branch with unmerged work, and fresh work.
        g.branch("feat/shipped", {"s.py": "s\n"}, days_ago=20)
        g.open(91, "feat/shipped")
        g.pulls[91].update(
            state="closed", merged=True, merged_at="2026-12-20T10:00:00Z"
        )
        g.branch("test/ci-lint", {"x.py": "x\n"}, days_ago=13)
        g.branch("test/keep-me", {"k.py": "k\n"}, days_ago=13)
        g.branch("codex/frontend-redesign", {"y.py": "y\n"}, days_ago=45)
        g.branch("feat/fresh", {"f.py": "f\n"}, days_ago=1)

    async def asyncTearDown(self) -> None:
        await self.git_service.github.aclose()
        await super().asyncTearDown()

    async def cleanup(self, **kwargs: Any):
        async with running_app(self.cicd) as cicd, running_app(self.git) as git:
            return await handle_cleanup(
                self.settings, transport=Router({CICD: cicd, GIT: git}), **kwargs
            )

    async def call(self, who: str, port: int, tool: str, **arguments: Any) -> Any:
        app = self.cicd if port == CICD else self.git
        async with running_app(app) as running:
            code, out = await run(
                f"http://127.0.0.1:{port}/mcp",
                self.keys[who],
                "call",
                tool,
                arguments,
                transport=httpx2.ASGITransport(app=running),
            )
        return code, out

    def decide(self, report_or_result: Any, state: str = "approved") -> None:
        """Christopher reviews the approval run in GitHub."""
        result = (
            report_or_result
            if isinstance(report_or_result, dict)
            else report_or_result.actions[0]["result"]
        )
        run_id = int(result["url"].rsplit("/", 1)[1])
        subject = Subject("cleanup", result["target"], result["fingerprint"])
        self.github.approve(run_id, result["request_id"], subject)
        if state == "rejected":
            self.github.runs[run_id]["conclusion"] = "failure"
            self.github.run_reviews[run_id][0]["state"] = "rejected"

    def branches(self) -> set[str]:
        return {
            r.removeprefix("heads/") for r in self.github.refs if r.startswith("heads/")
        }

    # ---- asking ----------------------------------------------------------------------

    async def test_the_weekly_run_asks_about_merged_branches_and_finished_demos_only(
        self,
    ) -> None:
        report = await self.cleanup()
        self.assertIsNone(report.error, render(report))
        self.assertEqual(report.decision, "ask")
        self.assertEqual(report.cleanup["branches"], ["feat/shipped", "test/ci-lint"])
        self.assertEqual(report.cleanup["quiet"], ["codex/frontend-redesign"])
        self.assertEqual(report.cleanup["kept"], ["test/keep-me"])
        self.assertTrue(report.request_id.startswith("apr-"))
        self.assertEqual(
            report.summary,
            f"asked for {report.request_id}: delete 2 merged branch(es) and finished demo(s)",
        )
        [asked] = report.actions
        self.assertEqual(asked["result"]["target"], "branches:2")
        run_id = int(asked["result"]["url"].rsplit("/", 1)[1])
        summary = self.github.runs[run_id]["inputs"]["summary"]
        self.assertIn("`feat/shipped`", summary)
        self.assertIn("`test/ci-lint`", summary)
        self.assertNotIn("codex/frontend-redesign", summary)
        text = render(report)
        self.assertIn(
            "quiet with unmerged work (Christopher's call): codex/frontend-redesign",
            text,
        )
        self.assertIn("Left out by LM_OPS_CLEANUP_KEEP: test/keep-me.", text)
        # The request keeps the names, for whoever acts on the approval.
        code, status = await self.call(
            DA, CICD, "check_approval", request_id=report.request_id
        )
        self.assertEqual(code, 0, status)
        self.assertEqual(status["branches"], ["feat/shipped", "test/ci-lint"])
        self.assertEqual(status["status"], "pending")
        # Asking again the same week finds the open request: no second run.
        again = await self.cleanup()
        self.assertEqual(again.decision, "none")
        self.assertEqual(again.request_id, report.request_id)
        self.assertIn("already asks about this list (pending)", again.why)
        self.assertEqual(len(self.github.runs), 1)

    async def test_a_dry_run_asks_nothing(self) -> None:
        report = await self.cleanup(dry_run=True)
        self.assertEqual(report.decision, "ask")
        self.assertEqual(report.actions, [])
        self.assertEqual(self.github.runs, {})

    async def test_nothing_to_clean_up_leaves_quiet_work_alone(self) -> None:
        for name in ("feat/shipped", "test/ci-lint", "test/keep-me"):
            del self.github.refs[f"heads/{name}"]
        report = await self.cleanup()
        self.assertEqual(report.decision, "none")
        self.assertEqual(
            report.summary,
            "nothing to do: no merged branches or finished test/ demos to delete",
        )
        self.assertEqual(self.github.runs, {})
        self.assertIn("codex/frontend-redesign", render(report))

    # ---- acting on the approval ----------------------------------------------------------

    async def test_an_approved_cleanup_deletes_exactly_that_list(self) -> None:
        asked = await self.cleanup()
        self.decide(asked)
        done = await self.cleanup(request_id=asked.request_id)
        self.assertIsNone(done.error, render(done))
        self.assertEqual(done.decision, "delete")
        self.assertEqual(done.cleanup["deleted"], ["feat/shipped", "test/ci-lint"])
        self.assertEqual(
            done.summary,
            f"deleted 2 of 2 branch(es) Christopher approved ({asked.request_id})",
        )
        self.assertEqual(
            self.branches(),
            {"master", "test/keep-me", "codex/frontend-redesign", "feat/fresh"},
        )
        # Spent: a second run does nothing.
        again = await self.cleanup(request_id=asked.request_id)
        self.assertEqual(again.decision, "none")
        self.assertIn("is used", again.why)

    async def test_an_approval_whose_event_was_missed_is_finished_by_the_next_run(
        self,
    ) -> None:
        asked = await self.cleanup()
        self.decide(asked)
        weekly = await self.cleanup()  # no --request-id: the timer, a week later
        self.assertEqual(weekly.decision, "delete")
        self.assertEqual(weekly.cleanup["deleted"], ["feat/shipped", "test/ci-lint"])

    async def test_a_branch_that_moved_after_the_approval_stops_the_whole_cleanup(
        self,
    ) -> None:
        asked = await self.cleanup()
        self.decide(asked)
        self.github.push("test/ci-lint", {"late.py": "work\n"})
        report = await self.cleanup(request_id=asked.request_id)
        self.assertIsNone(report.error, render(report))  # not retried: next week asks
        self.assertEqual(report.decision, "none")
        self.assertIn("the branches changed since", report.why)
        self.assertIn("feat/shipped", self.branches())  # nothing deleted

    async def test_a_no_stands_for_that_exact_list(self) -> None:
        asked = await self.cleanup()
        self.decide(asked, "rejected")
        report = await self.cleanup(request_id=asked.request_id)
        self.assertEqual(
            (report.decision, report.why), ("none", f"{asked.request_id} is rejected")
        )
        weekly = await self.cleanup()
        self.assertEqual(weekly.decision, "none")
        self.assertIn("Christopher said no to this exact list", weekly.why)
        self.assertEqual(len(self.github.runs), 1)  # not asked again
        self.assertIn("feat/shipped", self.branches())

    async def test_the_consoles_own_cleanup_is_left_to_christopher(self) -> None:
        code, asked = await self.call(
            OP,
            CICD,
            "request_approval",
            action="cleanup",
            target="branches:1",
            branches=["feat/shipped"],
            reason="by hand",
        )
        self.assertEqual(code, 0, asked)
        self.decide(asked)
        report = await self.cleanup(request_id=asked["request_id"])
        self.assertEqual(report.decision, "none")
        self.assertIn("asked for by operator-console", report.why)
        self.assertIn("feat/shipped", self.branches())

    # ---- the repository's health, for the exporter and the digest ------------------------

    async def test_the_exporter_and_the_digest_read_repo_health(self) -> None:
        exporter = agent_settings(self.tmp, EX, self.keys[EX])
        monitor = agent_settings(self.tmp, MA, self.keys[MA])
        async with running_app(self.git) as git:
            router = Router({GIT: git})
            data = await fetch_repo_health(
                exporter, self.keys[EX], cid="test-export-1", transport=router
            )

            def open_git() -> McpSession:
                return McpSession(
                    monitor.git_url,
                    self.keys[MA],
                    identity=MA,
                    correlation_id="test-digest-1",
                    transport=router,
                )

            line = await _repo_line(open_git)
        self.assertEqual(data["stale"], {"merged": 1, "demo": 2, "quiet": 1})
        self.assertEqual(line, f"Repo: {data['summary']}")
        self.assertIn("3 merged or finished demo(s) can go", line)
        self.assertIn("1 quiet with unmerged work (codex/frontend-redesign)", line)

        # The git server down: the digest says so and goes out anyway.
        def nowhere() -> McpSession:
            return McpSession(
                "http://127.0.0.1:9/mcp",
                self.keys[MA],
                identity=MA,
                correlation_id="test-digest-2",
                transport=httpx2.MockTransport(
                    lambda r: (_ for _ in ()).throw(httpx2.ConnectError("refused"))
                ),
            )

        self.assertTrue((await _repo_line(nowhere)).startswith("Repo: unknown ("))


HEALTH = {
    "open_count": 3,
    "draft_count": 1,
    "flagged": [96],
    "conflicting": [],
    "oldest_open_age_s": 432000,
    "merged_7d": 2,
    "merged_prev_7d": 1,
    "merged_30d": 3,
    "time_to_merge_s": {"p50": 10800, "p90": 36000},
    "master_commits_7d": 3,
    "branches": 8,
    "stale": {"merged": 2, "demo": 1, "quiet": 1},
    "release_tags": 1,
    "last_release": "staging-2026.12.28.1",
    "last_release_at": "2026-12-28T10:00:00Z",
    "commits_since_release": 1,
    "summary": "3 open PR(s)...",
}


class RepoMetricsTests(unittest.IsolatedAsyncioTestCase):
    def test_repo_prom_has_the_dashboards_series(self) -> None:
        text = render_metrics(repo_metrics(HEALTH))
        for line in (
            'lmops_repo_open_pull_requests{state="ready"} 2',
            'lmops_repo_open_pull_requests{state="draft"} 1',
            "lmops_repo_flagged_pull_requests 1",
            "lmops_repo_conflicting_pull_requests 0",
            "lmops_repo_oldest_open_pull_request_age_seconds 432000",
            'lmops_repo_merged_pull_requests{window="prev_7d"} 1',
            'lmops_repo_time_to_merge_seconds{quantile="0.9",window="30d"} 36000',
            'lmops_repo_master_commits{window="7d"} 3',
            "lmops_repo_branches 8",
            'lmops_repo_stale_branches{kind="quiet"} 1',
            "lmops_repo_release_tags 1",
            "lmops_repo_last_release_timestamp_seconds 1798452000",
            "lmops_repo_commits_since_release 1",
        ):
            self.assertIn(line, text)

    def test_a_quiet_repository_leaves_out_what_it_doesnt_have(self) -> None:
        quiet = HEALTH | {
            "open_count": 0,
            "draft_count": 0,
            "flagged": [],
            "oldest_open_age_s": None,
            "time_to_merge_s": {},
            "last_release": None,
            "last_release_at": None,
            "commits_since_release": None,
        }
        text = render_metrics(repo_metrics(quiet))
        self.assertIn('lmops_repo_open_pull_requests{state="ready"} 0', text)
        for absent in (
            "lmops_repo_oldest_open_pull_request_age_seconds ",
            "lmops_repo_time_to_merge_seconds{",
            "lmops_repo_last_release_timestamp_seconds ",
            "lmops_repo_commits_since_release ",
        ):
            self.assertNotIn(absent, text)

    async def test_an_export_writes_repo_prom_and_keeps_it_when_the_git_server_fails(
        self,
    ) -> None:
        directory = Path(tempfile.mkdtemp())

        async def ci() -> dict[str, Any]:
            raise ValueError("not in this test")

        async def history() -> list:
            return []

        async def repo() -> dict[str, Any]:
            return HEALTH

        first = await export(
            directory=directory,
            fetch_ci=ci,
            fetch_history=history,
            fetch_repo=repo,
            cid="test-export",
        )
        self.assertEqual(first.repo, "3 open PR(s)...")
        written = (directory / REPO_FILE).read_text()
        self.assertIn("lmops_repo_branches 8", written)

        async def down() -> dict[str, Any]:
            raise ValueError("the git server isn't answering")

        second = await export(
            directory=directory,
            fetch_ci=ci,
            fetch_history=history,
            fetch_repo=down,
            cid="test-export",
        )
        self.assertIn(
            "repo: the git server isn't answering; repo.prom left as it was",
            second.errors,
        )
        self.assertEqual((directory / REPO_FILE).read_text(), written)


class PickAndCommandLineTests(unittest.TestCase):
    def test_only_merged_work_and_demos_are_proposed(self) -> None:
        branches = [
            {"name": "feat/a", "reason": "merged in #5"},
            {"name": "test/b", "reason": "demo branch, #9 closed"},
            {"name": "test/keep-c", "reason": "demo branch, inactive for 9 days"},
            {"name": "fix/d", "reason": "inactive for 40 days"},
            {"name": "release/e", "reason": "merged in #7"},
        ]
        self.assertEqual(
            pick_cleanup(branches, ("test/keep-*", "release/*")),
            (["feat/a", "test/b"], ["fix/d"], ["test/keep-c", "release/e"]),
        )

    def test_cleanup_command_lines(self) -> None:
        for argv in (
            ["--request-id", "apr-0123456789ab"],  # an approval needs a target
            ["--cleanup", "--sha", "a" * 40],  # one target at a time
            ["--cleanup", "--request-id", "apr-x"],
        ):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                main(argv)
