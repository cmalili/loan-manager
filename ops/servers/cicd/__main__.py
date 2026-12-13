"""Run the `cicd` server:  python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env

--check validates the settings, then makes one GitHub call and one GHCR call
and prints the result, without starting the server.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

import uvicorn

from ops.common.audit import AuditLog
from ops.common.auth import KeyVerifier, load_identities
from ops.common.errors import OpsError
from ops.common.github import (
    AppInstallationAuth,
    GitHubAuth,
    GitHubClient,
    StaticTokenAuth,
)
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
        identities = load_identities(settings.identities_file)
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
    if args.check:
        print(
            f"Settings: OK. {len(identities)} identities; listening address {settings.base_url}."
        )
        return asyncio.run(check(settings))

    audit = AuditLog(settings.audit_dir / "cicd.jsonl", server="cicd")
    verifier = KeyVerifier(
        identities,
        on_rejected=lambda: audit.write({"event": "authentication_rejected"}),
    )
    server = build_server(
        make_service(settings),
        verifier=verifier,
        audit=audit,
        base_url=settings.base_url,
    )
    # Stateless: no session lives in this process, so any copy of the server can
    # answer any request (item 17 runs two copies behind a load balancer).
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, host=settings.host
    )
    logging.info(
        "cicd server for %s on %s/mcp (audit log %s)",
        settings.repo,
        settings.base_url,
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
