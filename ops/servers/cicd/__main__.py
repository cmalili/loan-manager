"""Run the `cicd` server:  python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env

--check validates the settings, the identities and the policy, then makes one
GitHub call and one GHCR call and prints the result, without starting the
server.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Iterable
from pathlib import Path

import uvicorn

from ops.common.audit import AuditLog, SecurityMonitor
from ops.common.auth import Identity, KeyVerifier, expiring, load_identities
from ops.common.errors import OpsError
from ops.common.github import (
    AppInstallationAuth,
    GitHubAuth,
    GitHubClient,
    StaticTokenAuth,
)
from ops.common.policy import Policy
from ops.common.reloading import ReloadingFile, check_trusted_file
from ops.servers.cicd.config import (
    CICD_PERMISSIONS,
    CicdSettings,
    ConfigError,
    load_settings,
    parse_env_file,
)
from ops.servers.cicd.registry import RegistryClient
from ops.servers.cicd.server import build_server
from ops.servers.cicd.service import CicdService


def describe_access(identities: Iterable[Identity], policy: Policy) -> list[str]:
    """Startup warnings: keys without a role, and keys to rotate."""
    identities = list(identities)
    notes = [
        f"{name} has a key but no role in the policy, so it can't do anything"
        for name in sorted({identity.name for identity in identities})
        if policy.role_of(name) is None
    ]
    notes.extend(expiring({identity.key_sha256: identity for identity in identities}))
    return notes


def github_auth(settings: CicdSettings) -> GitHubAuth:
    if settings.token_file:
        logging.warning(
            "Using a token file (development mode); servers in use run as their GitHub App."
        )
        return StaticTokenAuth(settings.token_file.read_text(encoding="utf-8"))
    assert settings.app_id is not None and settings.app_key_file is not None
    return AppInstallationAuth(
        settings.app_id,
        settings.app_key_file.read_text(encoding="utf-8"),
        settings.repo,
        CICD_PERMISSIONS,
    )


def make_service(settings: CicdSettings) -> CicdService:
    github = GitHubClient(settings.repo, github_auth(settings))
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.servers.cicd", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--env-file", type=Path, help="KEY=VALUE settings file")
    parser.add_argument(
        "--check",
        action="store_true",
        help="check settings and GitHub access, then exit",
    )
    args = parser.parse_args(argv)

    try:
        env = parse_env_file(args.env_file.expanduser()) if args.env_file else {}
        env.update(
            {
                key: value
                for key, value in os.environ.items()
                if key.startswith("LM_OPS_")
            }
        )
        settings = load_settings(env)
        for trusted in (settings.identities_file, settings.policy_file):
            check_trusted_file(trusted)
        identities = load_identities(settings.identities_file)
        policy = Policy.from_file(settings.policy_file)
    except (ConfigError, ValueError, OSError) as err:
        print(err, file=sys.stderr)
        return 2
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if settings.log_level != "debug":
        logging.getLogger("httpx2").setLevel(
            logging.WARNING
        )  # one line per GitHub request otherwise
    for note in describe_access(identities.values(), policy):
        logging.warning(note)
    if args.check:
        names = sorted({identity.name for identity in identities.values()})
        roles = ", ".join(
            f"{name} ({policy.role_of(name) or 'no role'})" for name in names
        )
        print(f"Settings: OK. Policy {policy.version}. Keys for: {roles}.")
        print(f"Listening address {settings.base_url}.")
        return asyncio.run(check(settings))

    audit = AuditLog(
        settings.audit_dir, "cicd", retention_days=settings.audit_retention_days
    )
    monitor = SecurityMonitor(audit)

    def rejected(reason: str, name: str | None) -> None:
        audit.write(
            {"event": "authentication_rejected", "reason": reason, "identity": name}
        )
        monitor.record("authentication_rejected", name)

    identities_file = ReloadingFile(
        settings.identities_file,
        load_identities,
        label="identities",
        on_reload=lambda ids: audit.write(
            {"event": "identities_reloaded", "keys": len(ids)}
        ),
        on_reject=lambda error: audit.write(
            {"event": "identities_reload_rejected", "error": error}
        ),
    )
    policy_file = ReloadingFile(
        settings.policy_file,
        Policy.from_file,
        label="policy",
        on_reload=lambda new: audit.write(
            {"event": "policy_reloaded", "policy_version": new.version}
        ),
        on_reject=lambda error: audit.write(
            {"event": "policy_reload_rejected", "error": error}
        ),
    )
    audit.write(
        {
            "event": "server_started",
            "policy_version": policy.version,
            "keys": len(identities),
        }
    )
    server = build_server(
        make_service(settings),
        verifier=KeyVerifier(identities_file.get, on_rejected=rejected),
        audit=audit,
        policy=policy_file.get,
        monitor=monitor,
        base_url=settings.base_url,
    )
    # Stateless: no session lives in this process, so any copy of the server can
    # answer any request (item 17 runs two copies behind a load balancer).
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, host=settings.host
    )
    logging.info(
        "cicd server for %s on %s/mcp (policy %s, audit log %s)",
        settings.repo,
        settings.base_url,
        policy.version,
        audit.path,
    )
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        access_log=False,
        server_header=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
