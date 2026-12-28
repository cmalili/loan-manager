"""Run the `git` server:  python -m ops.servers.git --env-file ~/.config/lm-ops/git.env

--check validates the settings, the identities and the policy, then reads the
repository's latest pull request and checks the App's write access, without
starting the server.
"""

from __future__ import annotations

import sys

from ops.common.errors import OpsError
from ops.common.github import GitHubClient
from ops.common.serve import github_auth, run_server
from ops.servers.git.config import GIT_PERMISSIONS, GitSettings, load_settings
from ops.servers.git.server import build_server
from ops.servers.git.service import GitService


def make_service(settings: GitSettings) -> GitService:
    github = GitHubClient(settings.repo, github_auth(settings, GIT_PERMISSIONS))
    return GitService(
        github,
        default_branch=settings.default_branch,
        scanner_check=settings.scanner_check,
        reviews_per_hour=settings.reviews_per_hour,
    )


async def check(settings: GitSettings) -> int:
    service = make_service(settings)
    try:
        pulls = await service.github.get_json(
            f"/repos/{settings.repo}/pulls", {"state": "all", "per_page": 1}
        )
        if pulls:
            latest = pulls[0]
            print(
                f"GitHub ({service.github.auth.kind}): OK. Latest PR #{latest['number']}: {latest['title'][:70]}"
            )
            gate, findings, _ = await service._gate(latest["head"]["sha"])
            print(
                f"Checks: OK. {gate.check} on #{latest['number']}: {gate.status}, {len(findings)} finding(s)."
            )
        else:
            print(f"GitHub ({service.github.auth.kind}): OK. No pull requests yet.")
        if service.github.auth.kind == "github-app":
            try:
                await service.github.verify_scope("write")
                print("GitHub write access (pull requests: reviews and labels): OK.")
            except OpsError as err:
                print(
                    f"GitHub write access: MISSING. {err.message}\nFix: {err.remediation}",
                    file=sys.stderr,
                )
                return 1
            missing = 0
            for scope, what in (
                (
                    "operations",
                    "Contents: Read and write (branches, commits, merges, tags)",
                ),
                ("approvals", "Actions: Read-only (Christopher's approval runs)"),
            ):
                try:
                    await service.github.verify_scope(scope)
                    print(f"Git operations, {what}: OK.")
                except OpsError as err:
                    missing += 1
                    print(
                        f"Git operations, {what}: MISSING. {err.message}\nFix: give "
                        "lm-ops-git that permission "
                        "(https://github.com/settings/apps/lm-ops-git/permissions), then "
                        "accept it on the installation "
                        "(https://github.com/settings/installations, Configure).",
                        file=sys.stderr,
                    )
            if missing:
                return 1
        return 0
    except OpsError as err:
        print(
            f"FAILED {err.code.value}: {err.message}\nFix: {err.remediation}",
            file=sys.stderr,
        )
        return 1
    finally:
        await service.github.aclose()


def build(settings: GitSettings, **access: object) -> object:
    return build_server(
        make_service(settings),
        approval_app_slug=settings.approval_app_slug,
        **access,  # type: ignore[arg-type]
    )


def main(argv: list[str] | None = None) -> int:
    return run_server(
        argv,
        name="git",
        description=__doc__.split("\n\n")[0],
        load_settings=load_settings,
        check=check,
        build=build,
    )


if __name__ == "__main__":
    sys.exit(main())
