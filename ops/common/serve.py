"""Start an ops MCP server: settings, keys, policy and audit, then HTTP on 127.0.0.1.

Every server starts the same way; only its settings, its `--check` and how it
builds its MCP server differ. `run_server` does the rest:

- `--env-file` settings (LM_OPS_* variables override them), checked at startup;
- identities and policy from files no other user can write, reloaded on change;
- one audit log per server, with security alerts on bursts of refusals;
- a limit on each identity's calls a minute (item 16b);
- stateless streamable HTTP (decision D14), on the loopback address only.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import uvicorn

from ops.common.audit import AuditLog, SecurityMonitor
from ops.common.auth import Identity, KeyVerifier, expiring, load_identities
from ops.common.github import AppInstallationAuth, GitHubAuth, StaticTokenAuth
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.common.ratelimit import RateLimiter
from ops.common.reloading import ReloadingFile, check_trusted_file
from ops.common.settings import ConfigError, ServerSettings, load_env
from ops.common.store import Store, StoreSettings, status_line

KEPT_STORE_CONNECTIONS = 4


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


def github_auth(
    settings: ServerSettings,
    scopes: Mapping[str, Mapping[str, str]],
    *,
    repo: str | None = None,
) -> GitHubAuth:
    """The server's GitHub App, with one down-scoped token per scope, for
    `repo` (by default the main repository)."""
    if settings.token_file:
        logging.warning(
            "Using a token file (development mode); servers in use run as their GitHub App."
        )
        return StaticTokenAuth(settings.token_file.read_text(encoding="utf-8"))
    assert settings.app_id is not None and settings.app_key_file is not None
    return AppInstallationAuth(
        settings.app_id,
        settings.app_key_file.read_text(encoding="utf-8"),
        repo or settings.repo,
        scopes,
    )


def run_server(
    argv: list[str] | None,
    *,
    name: str,
    description: str,
    load_settings: Callable[[Mapping[str, str]], Any],
    check: Callable[[Any], Awaitable[int]],
    build: Callable[..., Any],
) -> int:
    """`build(settings, verifier=, audit=, policy=, monitor=, guard=, base_url=)` returns the MCP server."""
    parser = argparse.ArgumentParser(
        prog=f"python -m ops.servers.{name}", description=description
    )
    parser.add_argument("--env-file", type=Path, help="KEY=VALUE settings file")
    parser.add_argument(
        "--check",
        action="store_true",
        help="check settings and GitHub access, then exit",
    )
    args = parser.parse_args(argv)

    try:
        settings = load_settings(load_env(args.env_file, os.environ))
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
        # One line per GitHub request otherwise.
        logging.getLogger("httpx2").setLevel(logging.WARNING)
    for note in describe_access(identities.values(), policy):
        logging.warning(note)
    store = Store(
        settings.store or StoreSettings(),
        application=f"lm-ops-{name}",
        keep=0 if args.check else KEPT_STORE_CONNECTIONS,
    )
    if args.check:
        names = sorted({identity.name for identity in identities.values()})
        roles = ", ".join(
            f"{who} ({policy.role_of(who) or 'no role'})" for who in names
        )
        print(f"Settings: OK. Policy {policy.version}. Keys for: {roles}.")
        print(f"Listening address {settings.base_url}.")
        print(asyncio.run(status_line(store)))
        return asyncio.run(check(settings))

    audit = AuditLog(
        settings.audit_dir, name, retention_days=settings.audit_retention_days
    )
    monitor = SecurityMonitor(audit)

    def rejected(reason: str, who: str | None) -> None:
        audit.write(
            {"event": "authentication_rejected", "reason": reason, "identity": who}
        )
        monitor.record("authentication_rejected", who)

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
    if problem := store.setup_problem():
        logging.warning(
            "Ops store not usable (%s): every write will be refused", problem
        )
    server = build(
        settings,
        verifier=KeyVerifier(identities_file.get, on_rejected=rejected),
        audit=audit,
        policy=policy_file.get,
        monitor=monitor,
        guard=WriteGuard(
            store,
            name,
            policy_file.get,
            limiter=RateLimiter(store, name, policy_file.get),
        ),
        base_url=settings.base_url,
    )
    # Stateless: no session lives in this process, so any copy of the server can
    # answer any request (item 17 runs two copies behind a load balancer).
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, host=settings.host
    )
    logging.info(
        "%s server for %s on %s/mcp (policy %s, audit log %s)",
        name,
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
