"""Run the `containers` server:  python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env

--check validates the settings, then reaches the rootless Docker daemon, the
staging database container, GitHub (as lm-ops-reader), the private incidents
repository (item 13a), GHCR and the ops store, without starting the server.
"""

from __future__ import annotations

import sys
from typing import Any

from ops.common import deployments
from ops.common.docker import DockerClient
from ops.common.errors import OpsError
from ops.common.github import GitHubClient
from ops.common.incidents import IncidentRepo
from ops.common.registry import RegistryClient
from ops.common.serve import github_auth, run_server
from ops.common.store import Store, StoreError
from ops.servers.containers import staging
from ops.servers.containers.config import (
    INCIDENT_READ_PERMISSIONS,
    READER_PERMISSIONS,
    ContainersSettings,
    load_settings,
)
from ops.servers.containers.server import build_server
from ops.servers.containers.service import ContainersService


def make_service(
    settings: ContainersSettings, *, store: Store | None = None, policy: Any = None
) -> ContainersService:
    github = GitHubClient(settings.repo, github_auth(settings, READER_PERMISSIONS))
    # The same App reads the private incidents repository (item 13a, D66).
    incidents = IncidentRepo(
        GitHubClient(
            settings.incidents_repo,
            github_auth(
                settings, INCIDENT_READ_PERMISSIONS, repo=settings.incidents_repo
            ),
        ),
        bot_login=settings.incident_bot,
    )
    if policy is None:
        from ops.common.policy import Policy

        loaded = Policy.from_file(settings.policy_file)
        policy = lambda: loaded  # noqa: E731
    return ContainersService(
        settings,
        docker=DockerClient(settings.docker_host),
        github=github,
        registry=RegistryClient(settings.owner),
        store=store
        if store is not None
        else (Store(settings.store) if settings.store else None),
        policy=policy,
        incidents=incidents,
    )


async def check(settings: ContainersSettings) -> int:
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
            version = await service.docker.version()
            rootless = any(
                "rootless" in str(c.get("Name", "")).lower()
                for c in version.get("Components", [])
            )
            print(
                f"Docker: OK. {version.get('Version')} (API {version.get('ApiVersion')}) at "
                f"{settings.docker_host}"
                + (
                    ""
                    if rootless
                    else "; it doesn't report rootless: is DOCKER_HOST lmops's daemon?"
                )
            )
            database = await service.docker.inspect(staging.DATABASE)
            if database is None:
                print(
                    "Staging database: MISSING. Apply the platform configuration "
                    "(docs/ops/platform.md).",
                    file=sys.stderr,
                )
                problems += 1
            else:
                state = database["State"]
                health = (state.get("Health") or {}).get("Status", "no healthcheck")
                print(f"Staging database: {state.get('Status')} ({health}).")
        except OpsError as err:
            fail("Docker", err)
        try:
            await service.github.verify_scope("read")
            runs = await service.github.get_json(
                f"/repos/{settings.repo}/actions/workflows/ci.yml/runs",
                {"branch": settings.default_branch, "per_page": 1},
            )
            latest = (runs.get("workflow_runs") or [{}])[0]
            sha = latest.get("head_sha")
            print(
                f"GitHub ({service.github.auth.kind}): OK. Latest CI on "
                f"{settings.default_branch}: {latest.get('conclusion') or latest.get('status')} "
                f"at {str(sha)[:12]}."
            )
            if sha:
                found = [
                    name
                    for name, repo in settings.images.items()
                    if await service.registry.digest(repo.rsplit("/", 1)[-1], sha)
                ]
                print(f"GHCR: {', '.join(found) or 'no'} image(s) for {sha[:12]}.")
        except OpsError as err:
            fail("GitHub/GHCR", err)
        try:
            found = await service.open_incidents(fresh=True)
            print(
                f"Incidents ({settings.incidents_repo}): OK. "
                + (
                    f"Open: {', '.join(f'#{i.number}' for i in found)}; restarts and "
                    "rollback requests are allowed while one is open, deploys wait."
                    if found
                    else "None open, so restart_service and request_rollback are refused."
                )
            )
        except OpsError as err:
            fail(
                f"Incidents ({settings.incidents_repo})",
                OpsError(
                    err.code,
                    err.message,
                    remediation="Give lm-ops-reader Issues: read and install it on the "
                    "incidents repository (docs/ops/containers.md, item 13a).",
                ),
            )
        if service.store is None:
            print("Ops store: NOT SET UP (deployments need it).", file=sys.stderr)
            problems += 1
        else:
            try:
                await service.store.require_schema()
                current = await deployments.current(service.store)
                print(
                    "Ops store: OK. Deployed: "
                    + (
                        f"#{current.id} at {current.sha[:12]}."
                        if current
                        else "nothing yet."
                    )
                )
            except (StoreError, OpsError) as err:
                fail("Ops store", err)
        try:
            service.secrets()
            print("Staging secrets: OK (3 files, readable only by you).")
        except OpsError as err:
            fail("Staging secrets", err)
        return 1 if problems else 0
    finally:
        await service.github.aclose()
        if service.incidents is not None:
            await service.incidents.github.aclose()
        await service.registry.aclose()
        await service.docker.aclose()
        await service.http.aclose()


def build(settings: ContainersSettings, **access: Any) -> object:
    guard = access.get("guard")
    service = make_service(
        settings,
        store=guard.store if guard is not None else None,
        policy=access.get("policy"),
    )
    return build_server(service, **access)


def main(argv: list[str] | None = None) -> int:
    return run_server(
        argv,
        name="containers",
        description=__doc__.split("\n\n")[0],
        load_settings=load_settings,
        check=check,
        build=build,
    )


if __name__ == "__main__":
    raise SystemExit(main())
