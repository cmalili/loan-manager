"""Item 15a: the iac server. Plans, approved applies, drift and what may be shown.

A stand-in `terraform` runs as a real child process in a real git checkout; it
answers from a scenario file, in the formats of Terraform 1.17's JSON output.
The approval goes through the cicd server's own code. CI also runs the same
service with the real Terraform (infra/terraform/platform/tests/iac_rehearsal.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2

from ops.common import deployments, plans
from ops.common.approvals import ACTIONS
from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.errors import OpsError
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.common.store import StoreError
from ops.console.call import run
from ops.servers.cicd.approvals import ApprovalService
from ops.servers.iac.config import READER_PERMISSIONS, IacSettings
from ops.servers.iac.server import build_server
from ops.servers.iac.service import IacService
from ops.servers.iac.terraform import (
    Terraform,
    error_text,
    missing_imports,
    read_plan,
)
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import (
    POLICY_FILE,
    REPO,
    REPO_ROOT,
    running_app,
    write_identities,
)

DA, OP, MA, IA, RA = (
    "deployment-agent-staging",
    "operator-console",
    "monitoring-agent-staging",
    "incident-agent-staging",
    "pr-review-agent",
)
URL = "http://127.0.0.1:18105/mcp"
API = f"/repos/{REPO}"
HAND = {"name": "lmops-monitoring", "aliases": ["grafana"]}


# ---- plans, as `terraform show -json` prints them --------------------------------


def container(name: str, **values: Any) -> dict[str, Any]:
    return {
        "name": f"lmops-{name}",
        "restart": "unless-stopped",
        "must_run": True,
        "env": ["GF_SECURITY_ADMIN_USER=admin"],
        "networks_advanced": [{"name": "lmops-monitoring", "aliases": [name]}],
        "network_data": [{"network_name": "lmops-monitoring", "ip_address": "1.2.3.4"}],
        **values,
    }


def changed(
    address: str,
    actions: list[str],
    before: Any,
    after: Any,
    **change: Any,
) -> dict[str, Any]:
    kind, name = address.split(".")
    return {
        "address": address,
        "mode": "managed",
        "type": kind,
        "name": name,
        "change": {"actions": actions, "before": before, "after": after, **change},
    }


def restart_changed_by_hand() -> dict[str, Any]:
    """`docker update --restart=no lmops-grafana`, seen by a plan."""
    real = container("grafana", restart="no")
    wanted = container("grafana")
    return {
        "resource_changes": [
            changed("docker_container.grafana", ["update"], real, wanted),
            changed("docker_network.ops", ["no-op"], {"name": "x"}, {"name": "x"}),
        ],
        "resource_drift": [
            changed("docker_container.grafana", ["update"], wanted, real)
        ],
    }


IN_SYNC: dict[str, Any] = {
    "resource_changes": [
        changed(
            "docker_container.grafana",
            ["no-op"],
            container("grafana"),
            container("grafana"),
        )
    ]
}


def governance_plan(**strict: bool) -> dict[str, Any]:
    def rules(value: bool) -> dict[str, Any]:
        return {
            "name": "master gate",
            "rules": [
                {
                    "deletion": True,
                    "required_status_checks": [
                        {"strict_required_status_checks_policy": value}
                    ],
                }
            ],
        }

    real = strict.get("real", False)
    return {
        "resource_changes": [
            changed(
                "github_repository_ruleset.master_gate",
                ["update"] if real else ["no-op"],
                rules(real),
                rules(False),
                importing={"id": "loan-manager:29433805"},
            ),
            changed(
                "github_repository_environment.staging_approval",
                ["no-op"],
                {"wait_timer": 0},
                {"wait_timer": 0},
                importing={"id": "loan-manager:staging-approval"},
            ),
        ]
    }


class PlanReadingTests(unittest.TestCase):
    def test_an_update_shows_the_values_that_differ(self) -> None:
        plan = read_plan(restart_changed_by_hand())
        [change] = plan.changes
        self.assertEqual(
            (change.address, change.action), ("docker_container.grafana", "update")
        )
        [attribute] = change.attributes
        self.assertEqual(
            (attribute.name, attribute.before, attribute.after),
            ("restart", "no", "unless-stopped"),
        )
        self.assertTrue(plan.by_hand(change))
        self.assertEqual(
            plan.counts, {"import": 0, "add": 0, "change": 1, "destroy": 0}
        )

    def test_values_that_could_hold_a_secret_are_never_shown(self) -> None:
        secret = "hunter2-hunter2"  # gitleaks:allow (a test value)
        before = {
            "env": ["A=1"],
            "command": ["--x"],
            "marked": "old",
            "note": "fine",
            "url": "http://x",
        }
        after = {
            "env": [f"A={secret}"],
            "command": [f"--password={secret}"],
            "marked": secret,
            "note": f"PASSWORD={secret}",
            "url": f"postgres://u:{secret}@h/db",
        }
        plan = read_plan(
            {
                "resource_changes": [
                    changed(
                        "docker_container.x",
                        ["update"],
                        before,
                        after,
                        after_sensitive={"marked": True},
                    )
                ]
            }
        )
        shown = {a.name: a.after for a in plan.changes[0].attributes}
        self.assertEqual(set(shown), {"env", "command", "marked", "note", "url"})
        self.assertIsNone(shown["env"])
        self.assertIsNone(shown["command"])
        self.assertIsNone(shown["marked"])
        self.assertNotIn(secret, json.dumps(shown))

    def test_replacements_count_twice_and_say_what_forces_them(self) -> None:
        plan = read_plan(
            {
                "resource_changes": [
                    changed(
                        "docker_container.prometheus",
                        ["delete", "create"],
                        container("prometheus", labels=[{"label": "h", "value": "1"}]),
                        container("prometheus", labels=[{"label": "h", "value": "2"}]),
                        after_unknown={"id": True, "network_data": True},
                        replace_paths=[["labels"]],
                    ),
                    changed("docker_volume.new", ["create"], None, {"name": "n"}),
                    changed("docker_volume.old", ["delete"], {"name": "o"}, None),
                ]
            }
        )
        self.assertEqual(
            plan.counts, {"import": 0, "add": 2, "change": 0, "destroy": 2}
        )
        replaced = plan.changes[0]
        self.assertEqual(replaced.replaces_because, ("labels",))
        self.assertNotIn("network_data", [a.name for a in replaced.attributes])

    def test_a_new_ip_address_after_a_reboot_is_not_a_change_by_hand(self) -> None:
        """The state records IP addresses; a reboot changes them. Only the
        attribute that differs decides whose change it is."""
        old, new = container("grafana"), container("grafana", image="sha256:new")
        moved = container(
            "grafana",
            network_data=[
                {"network_name": "lmops-monitoring", "ip_address": "9.9.9.9"}
            ],
        )
        plan = read_plan(
            {
                "resource_changes": [
                    changed(
                        "docker_container.grafana",
                        ["update"],
                        old | {"image": "a"},
                        new,
                    )
                ],
                "resource_drift": [
                    changed("docker_container.grafana", ["update"], old, moved)
                ],
            }
        )
        self.assertFalse(plan.by_hand(plan.changes[0]))
        self.assertEqual(plan.networks, {})

    def test_a_network_attached_by_hand_is_found(self) -> None:
        real = container(
            "grafana",
            network_data=[
                {"network_name": "lmops-monitoring"},
                {"network_name": "lmops-staging"},
            ],
        )
        plan = read_plan(
            {
                "resource_changes": [
                    changed("docker_container.grafana", ["no-op"], real, real)
                ]
            }
        )
        self.assertEqual(plan.changes, [])
        self.assertEqual(
            plan.networks, {"docker_container.grafana": "also on lmops-staging"}
        )

    def test_the_content_hash_ignores_everything_but_the_changes(self) -> None:
        first, second = restart_changed_by_hand(), restart_changed_by_hand()
        second["timestamp"] = "2027-01-02T00:00:00Z"
        self.assertEqual(
            read_plan(first).content_hash(), read_plan(second).content_hash()
        )
        self.assertNotEqual(
            read_plan(first).content_hash(), read_plan(IN_SYNC).content_hash()
        )

    def test_terraforms_errors_are_cleaned(self) -> None:
        text = error_text(
            "╷\n│ Error: nope\n│ \n│   POSTGRES_PASSWORD=abcdefgh123\n╵\n"
        )
        self.assertTrue(text.startswith("Error: nope\n"))
        self.assertNotIn("abcdefgh123", text)

    def test_an_import_that_does_not_exist_is_named(self) -> None:
        text = (
            "╷\n│ Error: Cannot import non-existent remote object\n│ \n"
            "│ While attempting to import an existing object to\n"
            '│ "github_repository_ruleset.master_gate", the provider detected that\n'
            "│ no object exists with the given id.\n╵\n"
        )
        self.assertEqual(
            missing_imports(text), ["github_repository_ruleset.master_gate"]
        )
        self.assertEqual(missing_imports("Error: 401 Bad credentials"), [])


# ---- the stand-in Terraform ------------------------------------------------------

STAND_IN = '''#!{python}
"""Answers like Terraform, from .stand-in/<folder>.json (see test_iac_server.py)."""
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
here = Path.cwd()
box = here.parents[2] / ".stand-in"
scenario_file = box / (here.name + ".json")
scenario = json.loads(scenario_file.read_text())
with (box / "calls.jsonl").open("a") as log:
    log.write(json.dumps({{"config": here.name, "args": args, "env": dict(os.environ)}}) + "\\n")

def leave(code, out="", err=""):
    sys.stdout.write(out); sys.stderr.write(err); sys.exit(code)

if args[0] == "version":
    leave(0, json.dumps({{"terraform_version": scenario.get("version", "1.17.3")}}))
if args[0] == "plan":
    time.sleep(scenario.get("plan_sleep", 0))
    if scenario.get("plan_err"):
        leave(1, err=scenario["plan_err"])
    plan = scenario["plan"]
    out = next(a for a in args if a.startswith("-out="))[5:]
    Path(out).write_text(json.dumps({{"nonce": time.time_ns(), "plan": plan}}))
    busy = any(c["change"]["actions"] != ["no-op"] for c in plan.get("resource_changes", []))
    leave(2 if busy else 0)
if args[0] == "show":
    leave(0, json.dumps(json.loads(Path(args[-1]).read_text())["plan"]))
if args[0] == "apply":
    json.loads(Path(args[-1]).read_text())
    time.sleep(scenario.get("apply_sleep", 0))
    if scenario.get("apply_err"):
        leave(1, err=scenario["apply_err"])
    scenario_file.write_text(json.dumps(scenario.get("then", scenario)))
    leave(0, "...\\nApply complete! Resources: 0 added, 1 changed, 0 destroyed.\\n")
leave(1, err="Error: unknown command")
'''


class FakeGitHub:
    """Commits, approval runs, the staging-approval environment, rulesets."""

    def __init__(self) -> None:
        self.ahead: dict[str, Any] | None = {"status": "identical", "files": []}
        self.down = False
        self.runs: dict[int, dict[str, Any]] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.cancelled: list[int] = []
        self.policies: list[dict[str, Any]] | None = [{"id": 77, "name": "master"}]
        self.edited = "2026-12-13T15:07:21-08:00"  # the ruleset

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if self.down:
            return httpx2.Response(503, json={"message": "down"})
        path = request.url.path.removeprefix(API + "/")
        parts = path.split("/")
        missing = httpx2.Response(404, json={"message": "Not Found"})
        if parts[0] == "compare":
            return (
                missing if self.ahead is None else httpx2.Response(200, json=self.ahead)
            )
        if path == "rulesets":
            return httpx2.Response(
                200,
                json=[{"name": "master gate", "updated_at": self.edited}],
            )
        if path.endswith("/deployment-branch-policies"):
            if self.policies is None:
                return missing
            return httpx2.Response(200, json={"branch_policies": self.policies})
        if path.endswith("approval.yml/dispatches"):
            given = json.loads(request.content)["inputs"]
            run_id = 900 + len(self.runs)
            self.runs[run_id] = {
                "id": run_id,
                "inputs": given,
                "path": ".github/workflows/approval.yml",
                "event": "workflow_dispatch",
                "head_branch": "master",
                "actor": {"login": "lm-ops-cicd[bot]"},
                "display_title": f"Approval {given['request_id']}: {given['action']} "
                f"{given['target']} @ {given['fingerprint']}",
                "status": "waiting",
                "conclusion": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
            }
            return httpx2.Response(
                200,
                json={
                    "workflow_run_id": run_id,
                    "html_url": self.runs[run_id]["html_url"],
                },
            )
        if parts[:2] == ["actions", "runs"]:
            run_id = int(parts[2])
            if parts[3:] == ["approvals"]:
                return httpx2.Response(200, json=self.reviews.get(run_id, []))
            if parts[3:] == ["cancel"]:
                self.cancelled.append(run_id)
                return httpx2.Response(202, json={})
            return httpx2.Response(200, json=self.runs[run_id])
        return missing

    def decide(self, run_id: int, state: str = "approved") -> None:
        self.reviews[run_id] = [
            {
                "state": state,
                "user": {"login": "cmalili"},
                "environments": [{"name": "staging-approval"}],
            }
        ]
        self.runs[run_id].update(status="completed", conclusion="success")


class Bench:
    """A git checkout with both configurations, and the stand-in Terraform."""

    def __init__(self, root: Path) -> None:
        self.root = root / "checkout"
        for name in ("platform", "governance"):
            folder = self.root / "infra/terraform" / name
            folder.mkdir(parents=True)
            (folder / "main.tf").write_text("# a configuration\n")
        (self.root / "infra/terraform/platform/data.tf").write_text(
            'resource "docker_volume" "ops_store" {\n  name = "x"\n\n'
            "  lifecycle {\n    prevent_destroy = true\n  }\n}\n\n"
            'resource "docker_container" "grafana" {\n  name = "y"\n}\n'
        )
        rules = self.root / "infra/monitoring"
        rules.mkdir(parents=True)
        (rules / "prometheus.yml").write_text("rules: 1\n")
        shutil.copy(
            REPO_ROOT / "infra/terraform/backup-state.sh", self.root / "infra/terraform"
        )
        (self.root / ".gitignore").write_text(".stand-in/\n")
        self.box = self.root / ".stand-in"
        self.box.mkdir()
        self.git("init", "-q", "-b", "master")
        self.commit = self.save("first")
        self.binary = root / "terraform"
        self.binary.write_text(STAND_IN.format(python=sys.executable))
        self.binary.chmod(0o755)
        self.state = root / "state/platform.tfstate"
        self.state.parent.mkdir()
        self.state.write_text(
            json.dumps(
                {
                    "serial": 12,
                    "terraform_version": "1.17.3",
                    "outputs": {"x": {"value": "an output value"}},
                    "resources": [
                        {
                            "mode": "managed",
                            "type": kind,
                            "name": name,
                            "instances": [{"attributes": {"env": ["A STATE VALUE"]}}],
                        }
                        for kind, name in (
                            ("docker_container", "grafana"),
                            ("docker_volume", "ops_store"),
                        )
                    ],
                }
            )
        )
        self.scenario("platform", plan=IN_SYNC)
        self.scenario("governance", plan=governance_plan())

    def git(self, *args: str) -> str:
        who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        return subprocess.run(
            ["git", *who, "-c", "commit.gpgsign=false", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def save(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def scenario(self, config: str, **scenario: Any) -> None:
        (self.box / f"{config}.json").write_text(json.dumps(scenario))

    def calls(self, verb: str | None = None) -> list[dict[str, Any]]:
        log = self.box / "calls.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        found = [json.loads(line) for line in lines]
        return [c for c in found if verb in (None, c["args"][0])]


def iac_stack(
    tmp: Path, store: Any, store_settings: Any, *, policy: Policy
) -> SimpleNamespace:
    """The iac server on its fakes, for the agents' tests (item 15b)."""
    bench, github = Bench(tmp), FakeGitHub()
    client = GitHubClient(
        REPO,
        StaticTokenAuth("reader-token"),
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(github)),
    )
    settings = IacSettings(
        host="127.0.0.1",
        port=18105,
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
        checkout=bench.root,
        terraform=str(bench.binary),
        state_file=bench.state,
        plan_timeout_s=30,
        apply_timeout_s=60,
    )
    service = IacService(
        settings,
        github=client,
        store=store,
        policy=lambda: policy,
        platform=Terraform(settings.platform_dir, binary=settings.terraform),
        governance=Terraform(settings.governance_dir, binary=settings.terraform),
        serving=True,
    )
    server = build_server(
        service,
        verifier=KeyVerifier(load_identities(settings.identities_file)),
        policy=lambda: policy,
        guard=WriteGuard(store, "iac", lambda: policy),
    )
    return SimpleNamespace(
        service=service, server=server, bench=bench, github=github, client=client
    )


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.bench = Bench(Path(self._tmp.name))
        self.terraform = Terraform(
            self.bench.root / "infra/terraform/platform",
            binary=str(self.bench.binary),
            environ={
                "PATH": os.environ["PATH"],
                "LM_OPS_IAC_APP_KEY_FILE": "/secret",
                "GITHUB_TOKEN": "not-for-terraform",
                "TF_VAR_secrets_dir": "/x",
            },
            docker_host="unix:///run/docker.sock",
            init_hint="run init",
        )
        self.out = Path(self._tmp.name) / "new.tfplan"

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_terraform_gets_a_small_environment(self) -> None:
        await self.terraform.plan(self.out, what="plan", timeout_s=20)
        [call] = self.bench.calls("plan")
        env = call["env"]
        self.assertEqual(env["DOCKER_HOST"], "unix:///run/docker.sock")
        self.assertEqual(env["TF_VAR_secrets_dir"], "/x")
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertFalse([name for name in env if name.startswith("LM_OPS")])

    async def test_plan_files_are_owner_only(self) -> None:
        await self.terraform.plan(self.out, what="plan", timeout_s=20)
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o600)

    async def test_a_run_that_takes_too_long_is_interrupted(self) -> None:
        self.bench.scenario("platform", plan=IN_SYNC, plan_sleep=30)
        started = time.monotonic()
        with self.assertRaises(OpsError) as caught:
            await self.terraform.plan(self.out, what="plan", timeout_s=0.5)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("longer than 0.5 s", caught.exception.message)

    async def test_the_usual_errors_say_what_to_do(self) -> None:
        for text, code, words in (
            ("Error: Error acquiring the state lock", "CONFLICT", "state lock"),
            ("Error: Saved plan is stale", "CONFLICT", "state changed"),
            ("Error: Instance cannot be destroyed", "CONFLICT", "prevent_destroy"),
            (
                "Error: Backend initialization required",
                "UPSTREAM_UNAVAILABLE",
                "isn't initialised",
            ),
            ("Error: something else", "UPSTREAM_UNAVAILABLE", "Terraform failed"),
        ):
            with self.subTest(text=text):
                self.bench.scenario("platform", plan=IN_SYNC, plan_err=text)
                with self.assertRaises(OpsError) as caught:
                    await self.terraform.plan(self.out, what="plan", timeout_s=20)
                self.assertEqual(caught.exception.code.value, code)
                self.assertIn(words, caught.exception.message)

    async def test_no_terraform_at_all(self) -> None:
        nothing = Terraform(self.terraform.folder, binary="/no/such/terraform")
        with self.assertRaises(OpsError) as caught:
            await nothing.version()
        self.assertIn("Install Terraform", caught.exception.remediation)


# ---- the server ------------------------------------------------------------------


@needs_store
class IacServerTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = Path(self._tmp.name)
        self.keys = write_identities(tmp, [DA, OP, MA, IA, RA])
        self.bench = Bench(tmp)
        self.github = FakeGitHub()
        self.policy = Policy.from_file(POLICY_FILE)
        self.client = GitHubClient(
            REPO,
            StaticTokenAuth("reader-token"),
            http=httpx2.AsyncClient(transport=httpx2.MockTransport(self.github)),
        )
        self.settings = IacSettings(
            host="127.0.0.1",
            port=18105,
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
            store=self.store_settings,
            checkout=self.bench.root,
            terraform=str(self.bench.binary),
            state_file=self.bench.state,
            plans_kept=2,
            plan_timeout_s=30,
            apply_timeout_s=60,
        )
        self.service = self.make_service()
        self.cicd = ApprovalService(
            SimpleNamespace(github=self.client, repo=REPO, default_branch="master"),
            self.store,
            lambda: self.policy,
            "lm-ops-cicd",
        )
        self.audit = AuditLog(self.settings.audit_dir, "iac")
        self.server = self.make_server(self.service)

    def make_service(self, **changes: Any) -> IacService:
        async def quick(_: float) -> None:
            await asyncio.sleep(0.01)

        return IacService(
            self.settings,
            github=self.client,
            store=self.store,
            policy=lambda: self.policy,
            platform=Terraform(
                self.settings.platform_dir, binary=self.settings.terraform
            ),
            governance=Terraform(
                self.settings.governance_dir, binary=self.settings.terraform
            ),
            **{"serving": True, "sleep": quick, **changes},
        )

    def make_server(self, service: IacService) -> Any:
        return build_server(
            service,
            verifier=KeyVerifier(load_identities(self.settings.identities_file)),
            audit=self.audit,
            policy=lambda: self.policy,
            guard=WriteGuard(self.store, "iac", lambda: self.policy),
        )

    async def asyncTearDown(self) -> None:
        await self.service.wait_idle()
        await self.client.aclose()
        self.audit.close()
        await super().asyncTearDown()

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

    async def ok(self, who: str, tool: str, **arguments: Any) -> Any:
        code, out = await self.call(who, tool, **arguments)
        self.assertEqual(code, 0, out)
        return out

    async def refused(self, who: str, tool: str, **arguments: Any) -> tuple[str, str]:
        code, out = await self.call(who, tool, **arguments)
        self.assertEqual(code, 1, out)
        return out["error"]["code"], out["error"]["message"]

    async def planned(self, **scenario: Any) -> dict[str, Any]:
        """Grafana's restart policy was changed by hand; a plan puts it back."""
        self.bench.scenario(
            "platform",
            **{
                "plan": restart_changed_by_hand(),
                "then": {"plan": IN_SYNC},
                **scenario,
            },
        )
        return await self.ok(DA, "plan_changes")

    async def asked(self, plan: dict[str, Any], who: str = DA) -> Any:
        return await self.cicd.request(
            action="apply",
            target=plan["target"],
            reason="item 15a test",
            requested_by=who,
            correlation_id=None,
        )

    async def approved(self, plan: dict[str, Any]) -> int:
        await self.asked(plan)
        run_id = max(self.github.runs)
        self.github.decide(run_id)
        return run_id

    async def apply(self, plan: dict[str, Any]) -> Any:
        out = await self.ok(
            DA, "apply_changes", plan=plan["plan"], reason="put it back"
        )
        await self.service.wait_idle()
        return out

    # ---- plans

    async def test_a_plan_says_what_it_would_do(self) -> None:
        plan = await self.planned()
        self.assertEqual(plan["plan"], 1)
        self.assertEqual(plan["target"], "platform:1")
        self.assertRegex(plan["fingerprint"], r"^[0-9a-f]{40}$")
        self.assertEqual(plan["commit"], self.bench.commit)
        self.assertEqual(
            plan["counts"], {"imported": 0, "add": 0, "change": 1, "destroy": 0}
        )
        self.assertEqual(
            plan["changes"],
            [
                {
                    "address": "docker_container.grafana",
                    "action": "update",
                    "attributes": [
                        {"name": "restart", "before": "no", "after": "unless-stopped"}
                    ],
                    "replaces_because": [],
                }
            ],
        )
        self.assertEqual(plan["blockers"], [])
        self.assertIn("action apply, target platform:1", plan["summary"])
        file = self.service.plan_file(1)
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(file.parent.stat().st_mode & 0o777, 0o700)

    async def test_nothing_to_change_makes_no_plan(self) -> None:
        plan = await self.ok(DA, "plan_changes")
        self.assertIsNone(plan["plan"])
        self.assertIn("Nothing to change", plan["summary"])
        self.assertEqual(list(self.settings.plans_dir.iterdir()), [])

    async def test_only_the_configuration_on_master_can_be_applied(self) -> None:
        (self.bench.root / "infra/monitoring/prometheus.yml").write_text("rules: 2\n")
        self.github.ahead = None  # a commit GitHub has never seen
        plan = await self.planned()
        self.assertEqual(
            plan["blockers"],
            [
                "uncommitted changes in infra/monitoring/prometheus.yml",
                f"{self.bench.commit[:12]} isn't on master",
            ],
        )
        with self.assertRaises(OpsError) as caught:
            await self.asked(plan)
        self.assertIn("is blocked", caught.exception.message)
        self.assertEqual(self.github.runs, {})

    async def test_a_checkout_behind_master_must_pull_first(self) -> None:
        self.github.ahead = {
            "status": "ahead",
            "files": [
                {"filename": "infra/terraform/platform/main.tf"},
                {"filename": "README.md"},
            ],
        }
        plan = await self.planned()
        [blocker] = plan["blockers"]
        self.assertIn(
            "newer platform files (infra/terraform/platform/main.tf)", blocker
        )
        # Newer commits that don't touch the platform don't matter.
        self.github.ahead["files"] = [{"filename": "README.md"}]
        self.assertEqual((await self.planned())["blockers"], [])

    async def test_github_down_blocks_the_plan(self) -> None:
        self.github.down = True
        plan = await self.planned()
        self.assertIn("GitHub didn't say", plan["blockers"][0])

    async def test_a_plan_that_destroys_data_is_blocked(self) -> None:
        plan = await self.planned(
            plan={
                "resource_changes": [
                    changed("docker_volume.grafana", ["delete"], {"name": "g"}, None)
                ]
            }
        )
        [blocker] = plan["blockers"]
        self.assertIn("destroy docker_volume.grafana and the data in it", blocker)

    async def test_effects_name_what_restarts(self) -> None:
        plan = await self.planned(
            plan={
                "resource_changes": [
                    changed(
                        f"docker_container.{name}",
                        ["delete", "create"],
                        container(name),
                        container(name, image="new"),
                    )
                    for name in ("ops_store", "blackbox")
                ]
            }
        )
        self.assertIn("The ops store restarts", plan["effects"][0])
        self.assertEqual(plan["effects"][1], "docker_container.blackbox is replaced.")

    async def test_only_the_newest_plan_files_are_kept(self) -> None:
        for _ in range(3):
            await self.planned()
        self.assertEqual(
            sorted(p.name for p in self.settings.plans_dir.iterdir()),
            ["platform-2.tfplan", "platform-3.tfplan"],
        )
        code, message = await self.refused(DA, "apply_changes", plan=1, reason="old")
        self.assertEqual(code, "CONFLICT")
        self.assertIn("its file is gone", message)

    # ---- the approval

    async def test_christopher_sees_the_plan_he_approves(self) -> None:
        plan = await self.planned()
        asked = await self.asked(plan)
        self.assertEqual(asked.fingerprint, plan["fingerprint"])
        [run_] = self.github.runs.values()
        inputs = run_["inputs"]
        self.assertEqual((inputs["action"], inputs["target"]), ("apply", "platform:1"))
        page = inputs["summary"]
        self.assertIn("| Plan | 0 to add, 1 to change, 0 to destroy |", page)
        self.assertIn(
            "| `docker_container.grafana` | `update` | `restart`: `no` → `unless-stopped` |",
            page,
        )
        self.assertIn(self.bench.commit[:12], page)
        self.assertLess(
            page.index("| Risk |"), page.index("### What Terraform will do")
        )

    async def test_an_approved_plan_is_applied_once(self) -> None:
        plan = await self.planned()
        code, message = await self.refused(DA, "apply_changes", plan=1, reason="early")
        self.assertEqual(code, "APPROVAL_REQUIRED")
        self.assertIn("none was requested", message)
        run_id = await self.approved(plan)
        started = await self.apply(plan)
        self.assertEqual(started["status"], "applying")
        status = await self.ok(DA, "get_plan_status", plan=1)
        self.assertEqual(status["status"], "applied", status)
        self.assertEqual(status["approval_run_id"], run_id)
        self.assertEqual(
            [s["name"] for s in status["steps"]], ["backup", "apply", "check"]
        )
        self.assertIn("1 changed", status["steps"][1]["detail"])
        self.assertIn("nothing left to change", status["steps"][2]["detail"])
        self.assertEqual(len(self.bench.calls("apply")), 1)
        self.assertFalse(self.service.plan_file(1).exists())
        self.assertEqual(len(list((self.bench.state.parent / "backups").iterdir())), 1)
        code, message = await self.refused(DA, "apply_changes", plan=1, reason="again")
        self.assertEqual(code, "CONFLICT")
        self.assertIn("already used (applied)", message)
        self.assertEqual(len(self.bench.calls("apply")), 1)

    async def test_an_approval_covers_one_saved_plan_only(self) -> None:
        """The same changes planned again are another file, so another hash."""
        first = await self.planned()
        await self.approved(first)
        second = await self.planned()
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        code, _ = await self.refused(DA, "apply_changes", plan=2, reason="not this one")
        self.assertEqual(code, "APPROVAL_REQUIRED")
        rows = [await plans.get(self.store, n) for n in (1, 2)]
        self.assertEqual(rows[0].content, rows[1].content)

    async def test_a_plan_file_that_changed_is_refused(self) -> None:
        plan = await self.planned()
        await self.approved(plan)
        file = self.service.plan_file(1)
        file.write_text(file.read_text() + " ")
        code, message = await self.refused(DA, "apply_changes", plan=1, reason="a test")
        self.assertEqual(code, "CONFLICT")
        self.assertIn("the hash differs", message)
        self.assertEqual(self.bench.calls("apply"), [])

    async def test_a_rejected_plan_is_not_applied(self) -> None:
        plan = await self.planned()
        await self.asked(plan)
        self.github.decide(max(self.github.runs), "rejected")
        code, message = await self.refused(DA, "apply_changes", plan=1, reason="a test")
        self.assertEqual(code, "APPROVAL_REQUIRED")
        self.assertIn("rejected", message)

    async def test_a_new_request_replaces_the_one_for_an_older_plan(self) -> None:
        await self.asked(await self.planned())
        await self.asked(await self.planned())
        self.assertEqual(self.github.cancelled, [900])

    async def test_a_changed_configuration_needs_a_new_plan(self) -> None:
        plan = await self.planned()
        await self.approved(plan)
        (self.bench.root / "README.md").write_text("unrelated\n")
        self.bench.save("docs")
        await self.service.check_apply(1)  # unrelated commits are fine
        (self.bench.root / "infra/monitoring/prometheus.yml").write_text("rules: 2\n")
        self.bench.save("rules")
        code, message = await self.refused(DA, "apply_changes", plan=1, reason="a test")
        self.assertEqual(code, "CONFLICT")
        self.assertIn("the configuration changed after it was made", message)

    async def test_an_old_plan_expires(self) -> None:
        plan = await self.planned()
        async with self.store.transaction() as cur:
            await cur.execute(
                "UPDATE platform_plans SET created_at = now() - interval '25 hours'"
            )
        with self.assertRaises(OpsError) as caught:
            await self.asked(plan)
        self.assertIn("older than 24 hours", caught.exception.message)

    async def test_a_plain_grant_is_no_way_around_the_approval(self) -> None:
        await self.planned()
        text = POLICY_FILE.read_text().replace(
            "          - { name: apply_changes, approval: required }\n",
            "          - apply_changes\n",
        )
        loose = Path(self._tmp.name) / "loose.yaml"
        loose.write_text(text)
        self.policy = Policy.from_file(loose)
        code, _ = await self.refused(DA, "apply_changes", plan=1, reason="a test")
        self.assertEqual(code, "APPROVAL_REQUIRED")
        self.assertEqual(self.bench.calls("apply"), [])

    async def test_a_frozen_apply_keeps_its_approval(self) -> None:
        plan = await self.planned()
        await self.approved(plan)
        await self.store.set_freeze(True, "test", "someone")
        code, _ = await self.refused(DA, "apply_changes", plan=1, reason="a test")
        self.assertEqual(code, "FROZEN")
        await self.store.set_freeze(False, "test", "someone")
        await self.apply(plan)
        self.assertEqual((await self.service.status(1)).status, "applied")

    # ---- applies and the deploy lock

    async def deployment(self, kind: str = "deploy", sha: str = "a" * 40) -> int | None:
        return await deployments.start(
            self.store,
            kind=kind,
            sha=sha,
            previous_sha=None,
            requested_by="test",
            correlation_id=None,
            approval_run_id=None,
        )

    async def test_an_apply_waits_for_a_deploy_and_the_reverse(self) -> None:
        plan = await self.planned(apply_sleep=1)
        await self.approved(plan)
        running = await self.deployment()
        code, message = await self.refused(DA, "apply_changes", plan=1, reason="a test")
        self.assertEqual(code, "CONFLICT")
        self.assertIn(f"deploy #{running} is running", message)
        await deployments.finish(self.store, running, "succeeded", None)
        # The refusal didn't use the approval up.
        out = await self.ok(DA, "apply_changes", plan=1, reason="a test")
        self.assertIsNone(await self.deployment())  # the lock is taken
        await self.service.wait_idle()
        row = await deployments.get(self.store, out["deployment_id"])
        self.assertEqual((row.kind, row.status), ("apply", "succeeded"))
        self.assertIsNotNone(await self.deployment())

    async def test_an_apply_is_not_what_staging_runs(self) -> None:
        running = await self.deployment(sha="b" * 40)
        await deployments.finish(self.store, running, "succeeded", None)
        plan = await self.planned()
        await self.approved(plan)
        await self.apply(plan)
        self.assertEqual((await deployments.current(self.store)).sha, "b" * 40)
        self.assertIsNone(
            await deployments.latest_success(self.store, self.bench.commit)
        )

    async def test_each_server_only_calls_its_own_runs_interrupted(self) -> None:
        apply = await self.deployment("apply")
        self.assertEqual(await deployments.interrupt(self.store), [])
        # --check runs beside the server and leaves its apply alone.
        beside = self.make_service(serving=False)
        await beside.state()
        self.assertIsNotNone(await deployments.running(self.store))
        # A server that starts again knows its old apply is gone.
        await self.make_service().plan(requested_by=DA, correlation_id=None)
        row = await deployments.get(self.store, apply)
        self.assertEqual(row.status, "failed")
        self.assertIn("the iac server stopped", row.error)

    async def test_a_failed_apply_says_so_and_cannot_be_repeated(self) -> None:
        plan = await self.planned(
            apply_err="╷\n│ Error: Unable to update a container: no such thing\n╵\n"
        )
        await self.approved(plan)
        await self.apply(plan)
        status = await self.ok(DA, "get_plan_status")
        self.assertEqual(status["status"], "failed")
        self.assertIn("Unable to update a container", status["error"])
        self.assertIn("check_drift shows what is left", status["error"])
        self.assertEqual([s["status"] for s in status["steps"]], ["ok", "failed"])
        code, _ = await self.refused(DA, "apply_changes", plan=1, reason="again")
        self.assertEqual(code, "CONFLICT")
        self.assertIsNotNone(await self.deployment())  # the lock is free

    async def test_the_result_is_recorded_after_the_store_restarts(self) -> None:
        """An apply may replace the ops store's own container."""
        plan = await self.planned()
        await self.approved(plan)
        finish, tries = deployments.finish, []

        async def flaky(*args: Any) -> None:
            tries.append(args[2])
            if len(tries) < 4:
                raise StoreError("can't reach the ops store")
            await finish(*args)

        deployments.finish = flaky  # type: ignore[assignment]
        try:
            await self.apply(plan)
        finally:
            deployments.finish = finish  # type: ignore[assignment]
        self.assertEqual(tries, ["succeeded"] * 4)
        self.assertEqual((await self.service.status(1)).status, "applied")

    # ---- drift

    async def test_in_sync(self) -> None:
        report = await self.ok(MA, "check_drift")
        self.assertFalse(report["drift"])
        self.assertEqual(report["summary"], "Platform: in sync. Governance: in sync.")
        self.assertIn("isn't visible to this server", report["governance"]["notes"][0])
        self.assertEqual(list(self.settings.plans_dir.iterdir()), [])
        self.assertEqual(self.bench.calls("apply"), [])

    async def test_a_change_by_hand_is_drift(self) -> None:
        self.bench.scenario("platform", plan=restart_changed_by_hand())
        report = await self.ok(MA, "check_drift", config="platform")
        self.assertIsNone(report["governance"])
        [item] = report["platform"]["items"]
        self.assertEqual(item["resource"], "docker_container.grafana")
        self.assertEqual(item["what"], "has restart no, and should have unless-stopped")
        self.assertEqual(item["cause"], "by hand")
        # Looking never takes the lock an apply by hand needs.
        self.assertIn("-lock=false", self.bench.calls("plan")[-1]["args"])

    async def test_a_newer_configuration_is_not_called_a_change_by_hand(self) -> None:
        plan = restart_changed_by_hand()
        del plan["resource_drift"]
        self.bench.scenario("platform", plan=plan)
        report = await self.ok(MA, "check_drift", config="platform")
        self.assertEqual(report["platform"]["items"][0]["cause"], "not applied")

    async def test_an_extra_network_is_drift_terraform_cannot_fix(self) -> None:
        real = container(
            "grafana",
            network_data=[
                {"network_name": "lmops-monitoring"},
                {"network_name": "lmops-staging"},
            ],
        )
        self.bench.scenario(
            "platform",
            plan={
                "resource_changes": [
                    changed("docker_container.grafana", ["no-op"], real, real)
                ]
            },
        )
        report = await self.ok(MA, "check_drift", config="platform")
        [item] = report["platform"]["items"]
        self.assertEqual(item["what"], "is also on lmops-staging")
        self.assertIn("docker network", item["fix"])

    async def test_a_comparison_that_fails_is_unknown(self) -> None:
        self.bench.scenario("platform", plan={}, plan_err="Error: no Docker here")
        report = await self.ok(MA, "check_drift")
        self.assertEqual(report["platform"]["status"], "unknown")
        self.assertIn("no Docker here", report["platform"]["summary"])
        self.assertEqual(report["governance"]["status"], "in_sync")

    async def test_governance_is_compared_with_a_read_only_token(self) -> None:
        self.bench.scenario("governance", plan=governance_plan(real=True))
        report = await self.ok(MA, "check_drift", config="governance")
        [item] = report["governance"]["items"]
        self.assertEqual(
            item["what"],
            "has rules.required_status_checks.strict_required_status_checks_policy "
            "true, and should have false",
        )
        self.assertEqual(item["cause"], "in GitHub")
        self.assertIn("Christopher decides", item["fix"])
        [plan, _] = self.bench.calls()
        self.assertIn("-var=master_deployment_policy_id=77", plan["args"])
        self.assertEqual(plan["env"]["GITHUB_TOKEN"], "reader-token")
        self.assertNotIn("reader-token", json.dumps(plan["args"]))
        self.assertEqual(set(READER_PERMISSIONS["read"].values()), {"read"})

    async def test_missing_governance_settings_are_drift(self) -> None:
        self.github.policies = None  # the environment is gone
        self.bench.scenario(
            "governance",
            plan={},
            plan_err="Error: Cannot import non-existent remote object\n\nWhile "
            'attempting to import an existing object to\n"github_repository_environment.'
            'staging_approval", the provider detected that no object exists',
        )
        report = await self.ok(MA, "check_drift", config="governance")
        [item] = report["governance"]["items"]
        self.assertEqual(
            (item["resource"], item["what"]),
            ("github_repository_environment.staging_approval", "is missing"),
        )

    async def test_an_extra_deployment_branch_is_drift(self) -> None:
        self.github.policies.append({"id": 78, "name": "test/*"})
        report = await self.ok(MA, "check_drift", config="governance")
        self.assertEqual(report["governance"]["items"][0]["what"], "also allows test/*")

    # ---- state

    async def test_the_state_summary_has_names_only(self) -> None:
        code, out = await self.call(MA, "get_state_summary")
        self.assertEqual(code, 0, out)
        self.assertEqual(
            out["resources"],
            [
                {"address": "docker_container.grafana", "protected": False},
                {"address": "docker_volume.ops_store", "protected": True},
            ],
        )
        self.assertEqual(out["serial"], 12)
        self.assertNotIn("VALUE", json.dumps(out).upper().replace("VALUES", ""))

    # ---- access

    async def test_who_may_do_what(self) -> None:
        everyone = {
            "plan_changes",
            "apply_changes",
            "get_plan_status",
            "check_drift",
            "get_state_summary",
        }
        reads = {"get_plan_status", "check_drift", "get_state_summary"}
        async with running_app(self.server) as app:
            for who, expected in (
                (DA, everyone),
                (OP, everyone),
                (MA, reads),
                (IA, reads),
                (RA, set()),
            ):
                with self.subTest(who=who):
                    _, tools = await run(
                        URL,
                        self.keys[who],
                        "tools",
                        None,
                        {},
                        transport=httpx2.ASGITransport(app=app),
                    )
                    self.assertEqual(set(tools), expected)
        code, _ = await self.refused(MA, "apply_changes", plan=1, reason="a test")
        self.assertEqual(code, "PERMISSION_DENIED")

    async def test_no_tool_can_name_governance_or_terraform_code(self) -> None:
        for tool in await self.server.list_tools():
            schema = tool.input_schema.get("properties", {})
            with self.subTest(tool=tool.name):
                if tool.name == "check_drift":
                    self.assertEqual(set(schema), {"config"})
                else:
                    self.assertLessEqual(set(schema), {"plan", "reason"})
        self.assertIn("apply", ACTIONS)


if __name__ == "__main__":
    unittest.main()
