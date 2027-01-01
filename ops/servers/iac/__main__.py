"""Run the `iac` server:  python -m ops.servers.iac --env-file ~/.config/lm-ops/iac.env

--check validates the settings, then checks Terraform's version, the checkout,
GitHub (as lm-ops-reader), the platform's state, and both configurations by
comparing them with what is really there, without starting the server. It
changes nothing.
"""

from __future__ import annotations

import sys
from typing import Any

from ops.common.errors import OpsError
from ops.common.github import GitHubClient
from ops.common.serve import github_auth, run_server
from ops.common.store import Store, StoreError
from ops.servers.iac.config import READER_PERMISSIONS, IacSettings, load_settings
from ops.servers.iac.server import build_server
from ops.servers.iac.service import IacService
from ops.servers.iac.terraform import Terraform

TERRAFORM_VERSION = "1.17."  # required_version in both configurations


def make_service(
    settings: IacSettings,
    *,
    store: Store | None = None,
    policy: Any = None,
    serving: bool = False,
) -> IacService:
    if policy is None:
        from ops.common.policy import Policy

        loaded = Policy.from_file(settings.policy_file)
        policy = lambda: loaded  # noqa: E731
    return IacService(
        settings,
        github=GitHubClient(settings.repo, github_auth(settings, READER_PERMISSIONS)),
        store=store
        if store is not None
        else (Store(settings.store) if settings.store else None),
        policy=policy,
        serving=serving,
        platform=Terraform(
            settings.platform_dir,
            binary=settings.terraform,
            docker_host=settings.docker_host,
            init_hint=f"As lmops, in ~/loan-manager: {settings.init_command('platform')}",
        ),
        governance=Terraform(
            settings.governance_dir,
            binary=settings.terraform,
            init_hint=f"As lmops, in ~/loan-manager: {settings.init_command('governance')}",
        ),
    )


async def check(settings: IacSettings) -> int:
    service = make_service(settings)
    problems = 0

    def fail(what: str, err: Exception) -> None:
        nonlocal problems
        problems += 1
        fix = getattr(err, "remediation", "")
        print(
            f"{what}: FAILED. {getattr(err, 'message', err)}"
            + (f"\nFix: {fix}" if fix else ""),
            file=sys.stderr,
        )

    try:
        try:
            version = await service.platform.version()
            if version.startswith(TERRAFORM_VERSION):
                print(f"Terraform: OK. {version}.")
            else:
                problems += 1
                print(
                    f"Terraform: {version}, but the configurations need "
                    f"{TERRAFORM_VERSION}x (docs/ops/platform.md, part A).",
                    file=sys.stderr,
                )
        except OpsError as err:
            fail("Terraform", err)
        try:
            await service.github.verify_scope("read")
            checkout = await service.checkout()
            blockers = checkout.blockers(settings.default_branch)
            print(
                f"Checkout: {checkout.commit[:12]} on {settings.default_branch}. "
                + (
                    f"Plans are blocked: {'; '.join(blockers)}."
                    if blockers
                    else "Its platform files are the newest."
                )
            )
        except OpsError as err:
            fail(f"Checkout and GitHub ({service.github.auth.kind})", err)
        try:
            state = await service.state()
            print(f"Platform state: OK. {state.summary}")
        except OpsError as err:
            fail("Platform state", err)
        if service.store is None:
            problems += 1
            print("Ops store: NOT SET UP (plans need it).", file=sys.stderr)
        else:
            try:
                await service.store.require_schema()
            except StoreError as err:
                fail("Ops store", err)
        try:
            report = await service.drift("both")
            for part in (report.platform, report.governance):
                assert part is not None
                unknown = part.status == "unknown"
                problems += unknown
                print(part.summary, file=sys.stderr if unknown else sys.stdout)
                for note in part.notes:
                    print(
                        f"  {'Fix: ' if unknown else ''}{note}",
                        file=sys.stderr if unknown else sys.stdout,
                    )
        except OpsError as err:
            fail("Comparison", err)
        return 1 if problems else 0
    finally:
        await service.github.aclose()


def build(settings: IacSettings, **access: Any) -> object:
    guard = access.get("guard")
    service = make_service(
        settings,
        store=guard.store if guard is not None else None,
        policy=access.get("policy"),
        serving=True,
    )
    return build_server(service, **access)


def main(argv: list[str] | None = None) -> int:
    return run_server(
        argv,
        name="iac",
        description=__doc__.split("\n\n")[0],
        load_settings=load_settings,
        check=check,
        build=build,
    )


if __name__ == "__main__":
    raise SystemExit(main())
