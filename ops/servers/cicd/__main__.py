"""Run the `cicd` server:  python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env

--check validates the settings, the identities and the policy, then makes one
GitHub call and one GHCR call and prints the result, without starting the
server.
"""

from __future__ import annotations

import sys
from typing import Any

from ops.common.approvals import WORKFLOW_FILE
from ops.common.errors import OpsError
from ops.common.github import GitHubClient
from ops.common.serve import github_auth, run_server
from ops.servers.cicd.approvals import ApprovalService
from ops.servers.cicd.config import CICD_PERMISSIONS, CicdSettings, load_settings
from ops.servers.cicd.registry import RegistryClient
from ops.servers.cicd.server import build_server
from ops.servers.cicd.service import CicdService


def make_service(settings: CicdSettings) -> CicdService:
    github = GitHubClient(settings.repo, github_auth(settings, CICD_PERMISSIONS))
    registry = RegistryClient(settings.owner)
    return CicdService(
        github, registry, default_branch=settings.default_branch, images=settings.images
    )


async def check(settings: CicdSettings) -> int:
    service = make_service(settings)
    try:
        status = await service.pipeline_status(
            branch=None,
            pr=None,
            commit=None,
            workflow=None,
            limit=1,
            include_jobs=False,
        )
        print(f"GitHub ({service.github.auth.kind}): OK. {status.summary}")
        if status.runs:
            artifacts = await service.list_artifacts(
                run_id=None, commit=status.runs[0].commit_sha
            )
            for image in artifacts.images:
                if image.error:
                    state = f"couldn't check ({image.error})"
                else:
                    state = (
                        f"published, {image.digest}"
                        if image.published
                        else "not published"
                    )
                print(f"GHCR: {image.image}:{image.tag[:7]} {state}")
        if service.github.auth.kind == "github-app":
            try:
                await service.github.verify_scope("write")
                print(
                    "GitHub write access (Actions and issues, for item 5's tools): OK."
                )
            except OpsError as err:
                print(
                    f"GitHub write access: MISSING. {err.message}\nFix: {err.remediation}\n"
                    "Read tools still work; rerun, cancel, trigger and escalate will fail.",
                    file=sys.stderr,
                )
                return 1
        workflows, _ = await service.workflows()
        approval = next((w for w in workflows if w["file"] == WORKFLOW_FILE), None)
        if approval is None:
            print(
                f"Approvals: {WORKFLOW_FILE} isn't on {settings.default_branch} yet, so "
                "request_approval will fail until the item 8 pull request is merged."
            )
        else:
            print(
                f"Approvals: {WORKFLOW_FILE} is {approval['state']}; runs count only when "
                f"{settings.app_slug}[bot] started them."
            )
        return 0
    except OpsError as err:
        print(
            f"FAILED {err.code.value}: {err.message}\nFix: {err.remediation}",
            file=sys.stderr,
        )
        return 1
    finally:
        await service.github.aclose()
        await service.registry.aclose()


def build(settings: CicdSettings, **access: Any) -> object:
    service = make_service(settings)
    policy, guard = access.get("policy"), access.get("guard")
    approvals = None
    if policy is not None:
        # Approval requests and uses live in the ops store, with the guard's counts.
        store = guard.store if guard is not None else None
        approvals = ApprovalService(service, store, policy, settings.app_slug)
    return build_server(service, approvals=approvals, **access)


def main(argv: list[str] | None = None) -> int:
    return run_server(
        argv,
        name="cicd",
        description=__doc__.split("\n\n")[0],
        load_settings=load_settings,
        check=check,
        build=build,
    )


if __name__ == "__main__":
    sys.exit(main())
