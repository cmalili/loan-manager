"""The iac server's own code against the real Terraform (item 15a).

rehearse.sh runs it at the end, on the CI runner's Docker, with the platform
up and the ops store empty. It changes things by hand, the way a person would,
and checks that the server finds them, plans the fix and applies it; then it
applies a change that replaces the ops store itself, the one container the
server needs to record the result. Last, it compares the real GitHub settings
with `governance`, signed in with the job's read-only token.

Unit tests cover the approval (ops/tests/test_iac_server.py); here the apply
starts as if it had been checked.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from ops.common import plans
from ops.common.errors import OpsError
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.policy import Policy
from ops.common.settings import DEFAULT_POLICY_FILE
from ops.common.store import Store, StoreSettings
from ops.servers.iac.config import REPO_ROOT, IacSettings
from ops.servers.iac.service import IacService
from ops.servers.iac.terraform import Terraform

REPO = "cmalili/loan-manager"
passed: list[str] = []


def ok(what: str) -> None:
    print(f"ok: {what}", flush=True)
    passed.append(what)


def need(condition: object, what: str, seen: object = "") -> None:
    if not condition:
        print(f"::error::{what}", flush=True)
        print(seen, flush=True)
        sys.exit(1)


def sh(*args: str) -> str:
    return subprocess.run(
        args, cwd=REPO_ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(message: str) -> None:
    """The server plans committed files only. This is the runner's throwaway clone."""
    who = ["-c", "user.name=rehearsal", "-c", "user.email=rehearsal@example.invalid"]
    sh("git", *who, "commit", "-q", "-a", "-m", message)


class RehearsalGitHub(GitHubClient):
    """GitHub as it is, except that this clone's commit counts as master's."""

    async def get_json(self, path: str, params: Any = None, **options: Any) -> Any:
        if "/compare/" in path:
            return {"status": "identical", "files": []}
        return await super().get_json(path, params, **options)


async def apply(service: IacService, plan_id: int) -> Any:
    await service.start_apply(
        plan_id, requested_by="rehearsal", correlation_id=None, approval_run_id=plan_id
    )
    await service.wait_idle()
    status = await service.status(plan_id)
    need(status.status == "applied", f"Plan {plan_id} wasn't applied", status)
    need(
        "nothing left to change" in status.steps[-1].detail,
        "The check after the apply found more to change",
        status,
    )
    return status


async def main() -> None:
    secrets_dir = Path(os.environ["TF_VAR_secrets_dir"])
    state = Path(os.environ["REHEARSAL_STATE"])
    store = Store(StoreSettings(password_file=secrets_dir / "ops-store.password"))
    await store.init()
    settings = IacSettings(
        host="127.0.0.1",
        port=18105,
        repo=REPO,
        default_branch="master",
        app_id=None,
        app_key_file=None,
        token_file=None,
        identities_file=Path("/nonexistent"),
        policy_file=DEFAULT_POLICY_FILE,
        audit_dir=Path("/nonexistent"),
        audit_retention_days=1,
        log_level="info",
        docker_host="unix:///var/run/docker.sock",
        state_file=state,
    )
    policy = Policy.from_file(DEFAULT_POLICY_FILE)
    github = RehearsalGitHub(REPO, StaticTokenAuth(os.environ["GITHUB_TOKEN"]))
    service = IacService(
        settings,
        github=github,
        store=store,
        policy=lambda: policy,
        platform=Terraform(settings.platform_dir, docker_host=settings.docker_host),
        governance=Terraform(settings.governance_dir),
        serving=True,
    )
    said: list[str] = []  # everything the tools answered, for the last check

    async def ask(call: Any) -> Any:
        answer = await call
        said.append(answer.model_dump_json())
        return answer

    commit("rehearsal: what the steps above changed")
    report = await ask(service.drift("platform"))
    need(report.platform.status == "in_sync", "The platform should be in sync", report)
    ok("iac: the platform is in sync")

    # By hand: no restart after a reboot, a stopped exporter, and Grafana on
    # staging's network, which Terraform itself doesn't notice.
    sh("docker", "update", "--restart=no", "lmops-grafana")
    sh("docker", "stop", "lmops-blackbox")
    sh("docker", "network", "connect", "lmops-staging", "lmops-grafana")
    report = await ask(service.drift("platform"))
    found = {(i.resource, i.what, i.cause) for i in report.platform.items}
    need(
        found
        == {
            (
                "docker_container.grafana",
                "has restart no, and should have unless-stopped",
                "by hand",
            ),
            ("docker_container.grafana", "is also on lmops-staging", "by hand"),
            ("docker_container.blackbox", "is stopped, and should run", "by hand"),
        },
        "check_drift should name the three changes made by hand",
        report.model_dump_json(indent=2),
    )
    ok("iac: check_drift names three changes made by hand, an extra network included")

    plan = await ask(service.plan(requested_by="rehearsal", correlation_id=None))
    need(
        plan.counts.model_dump() == {"imported": 0, "add": 0, "change": 2, "destroy": 0}
        and not plan.blockers,
        "The plan should change Grafana and the exporter in place",
        plan.model_dump_json(indent=2),
    )
    assert plan.plan is not None
    file = service.plan_file(plan.plan)
    saved = file.read_bytes()
    file.write_bytes(saved + b" ")
    try:
        await service.check_apply(plan.plan)
        need(False, "A plan file that changed was accepted")
    except OpsError as err:
        need("the hash differs" in err.message, "The wrong refusal", err.message)
    file.write_bytes(saved)
    await ask(apply(service, plan.plan))
    policy_now = sh(
        "docker", "inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", "lmops-grafana"
    )
    running = sh("docker", "inspect", "-f", "{{.State.Running}}", "lmops-blackbox")
    need(
        (policy_now, running) == ("unless-stopped", "true"),
        "The apply didn't undo the changes made by hand",
        (policy_now, running),
    )
    ok("iac: a saved plan undoes them; a tampered plan file is refused")
    sh("docker", "network", "disconnect", "lmops-staging", "lmops-grafana")
    report = await ask(service.drift("platform"))
    need(report.platform.status == "in_sync", "Drift is left", report)

    # A reviewed change that replaces the ops store, where the server records
    # what it does: the record must still be complete afterwards.
    config = settings.platform_dir / "ops_store.tf"
    user = '"POSTGRES_USER=lmops_ops",'
    config.write_text(config.read_text().replace(user, f'{user} "TZ=UTC",'))
    plan = await ask(service.plan(requested_by="rehearsal", correlation_id=None))
    need(
        plan.blockers
        == ["uncommitted changes in infra/terraform/platform/ops_store.tf"],
        "Uncommitted files should block the plan",
        plan.blockers,
    )
    commit("rehearsal: another variable for the ops store")
    plan = await ask(service.plan(requested_by="rehearsal", correlation_id=None))
    need(
        [(c.address, c.action) for c in plan.changes]
        == [("docker_container.ops_store", "replace")]
        and "ops store restarts" in plan.effects[0],
        "The plan should replace the ops store's container only",
        plan.model_dump_json(indent=2),
    )
    assert plan.plan is not None
    # The agents tell "the same change" from a new one by this hash (item 15b).
    # With the real Terraform it must not move from one plan to the next.
    again = await service.plan(requested_by="rehearsal", correlation_id=None)
    assert again.plan is not None
    first, second = [await plans.get(store, n) for n in (plan.plan, again.plan)]
    assert first is not None and second is not None
    need(
        first.content == second.content and first.sha256 != second.sha256,
        "Planning the same change twice should give the same content hash",
        (first.content, second.content),
    )
    ok("iac: the same change planned twice is recognised as the same change")
    before = sh("docker", "inspect", "-f", "{{.Id}}", "lmops-ops-store")
    status = await ask(apply(service, plan.plan))
    after = sh("docker", "inspect", "-f", "{{.Id}}", "lmops-ops-store")
    need(before != after, "The ops store's container wasn't replaced")
    need(
        [s.name for s in status.steps] == ["backup", "apply", "check"],
        "The record of an apply that replaced the ops store isn't complete",
        status,
    )
    ok("iac: an apply that replaces the ops store itself is recorded completely")

    # The same restart policy changed by hand once more: the server finds the
    # earlier plan, and that its apply had worked (so an agent asks again).
    sh("docker", "update", "--restart=no", "lmops-grafana")
    sh("docker", "stop", "lmops-blackbox")
    report = await ask(service.drift("platform"))
    earlier = report.platform.earlier
    need(
        earlier is not None and (earlier.status, earlier.worked) == ("applied", True),
        "A change that came back should be matched with its earlier plan",
        report.platform.model_dump_json(indent=2),
    )
    sh("docker", "update", "--restart=unless-stopped", "lmops-grafana")
    sh("docker", "start", "lmops-blackbox")
    ok("iac: a change that comes back is matched with the plan that undid it before")

    summary = await ask(service.state())
    protected = {r.address for r in summary.resources if r.protected}
    need(
        protected
        == {
            "docker_volume.ops_store",
            "docker_volume.staging_db",
            "docker_volume.prometheus",
        },
        "The state summary should mark the three protected volumes",
        summary,
    )
    async with store.transaction() as cur:
        await cur.execute("SELECT details::text AS text FROM platform_plans")
        said += [row["text"] for row in await cur.fetchall()]
    for name in ("ops-store.password", "staging-db.password", "grafana-admin.password"):
        need(
            (secrets_dir / name).read_text().strip() not in "\n".join(said),
            f"{name} leaked into an answer or a plan's record",
        )
    ok("iac: no password in any answer or plan record")

    report = await ask(service.drift("governance"))
    assert report.governance is not None
    print(json.dumps(report.governance.model_dump(), indent=2))
    # A difference is Christopher's business, not this pull request's; not
    # being able to compare is a fault here.
    need(
        report.governance.status != "unknown",
        "The GitHub settings couldn't be compared with a read-only token",
        report.governance.summary,
    )
    ok(f"iac: a read-only token is enough: {report.governance.summary}")

    await github.aclose()
    Path(os.environ["REHEARSAL_PASSED"]).write_text("\n".join(passed) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
