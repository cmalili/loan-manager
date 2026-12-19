"""Settings for the `containers` server, from environment variables, checked at startup.

Like the other servers it holds file paths, never secrets. Its GitHub App,
lm-ops-reader, can only read: it checks CI results and verifies approvals.
The staging secrets (database password, the backend's signing key, the smoke
test user's password) are files under ~/.config/lm-ops, readable only by lmops.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ops.common.docker import socket_path
from ops.common.settings import (  # noqa: F401 - re-exported for the server and tests
    ConfigError,
    ServerSettings,
    private_file_problem,
    raise_problems,
    server_settings,
)

# lm-ops-reader reads only: workflow runs and their approvals, commits.
READER_PERMISSIONS = {
    "read": {"actions": "read", "contents": "read", "metadata": "read"},
}

SECRET_FILES = {
    "db_password": "staging-db.password",
    "auth_secret": "staging-auth.secret",
    "smoke_password": "staging-smoke.password",
}


@dataclass(frozen=True)
class ContainersSettings(ServerSettings):
    docker_host: str = "unix:///run/user/1000/docker.sock"
    secrets_dir: Path = Path("~/.config/lm-ops").expanduser()
    backup_dir: Path = Path("~/.local/share/lm-ops/backups/staging").expanduser()
    backups_kept: int = 20
    # Where the host reaches staging (design section 9).
    api_url: str = "http://127.0.0.1:18000"
    frontend_url: str = "http://127.0.0.1:13000"
    ready_timeout_s: int = 180
    # Approval runs count only when this App started them (item 8).
    approval_app_slug: str = "lm-ops-cicd"
    smoke_email: str = "smoke@staging.loan-manager.invalid"
    images: dict[str, str] = field(default_factory=dict)

    def secret_path(self, name: str) -> Path:
        return self.secrets_dir / SECRET_FILES[name]


def load_settings(env: Mapping[str, str]) -> ContainersSettings:
    problems: list[str] = []
    common = server_settings(env, "containers", 18104, problems)

    docker_host = env.get("LM_OPS_CONTAINERS_DOCKER_HOST") or env.get("DOCKER_HOST", "")
    if not docker_host:
        docker_host = f"unix:///run/user/{os.getuid()}/docker.sock"
    try:
        socket_path(docker_host)
    except ValueError as err:
        problems.append(f"LM_OPS_CONTAINERS_DOCKER_HOST: {err}")

    secrets_dir = Path(
        env.get("LM_OPS_CONTAINERS_SECRETS_DIR", "~/.config/lm-ops")
    ).expanduser()
    for name in SECRET_FILES.values():
        path = secrets_dir / name
        if not path.exists():
            problems.append(
                f"{path} is missing: the staging secrets (docs/ops/containers.md, setup)"
            )
            continue
        problem = private_file_problem(path, name)
        if problem:
            problems.append(problem)

    backup_dir = Path(
        env.get("LM_OPS_CONTAINERS_BACKUP_DIR", "~/.local/share/lm-ops/backups/staging")
    ).expanduser()

    def number(name: str, default: int, low: int, high: int) -> int:
        try:
            value = int(env.get(name, str(default)))
            if not low <= value <= high:
                raise ValueError
            return value
        except ValueError:
            problems.append(f"{name} must be a whole number from {low} to {high}")
            return default

    backups_kept = number("LM_OPS_CONTAINERS_BACKUPS_KEPT", 20, 3, 200)
    ready_timeout_s = number("LM_OPS_CONTAINERS_READY_TIMEOUT_S", 180, 30, 900)

    slug = env.get("LM_OPS_APPROVAL_APP_SLUG", "lm-ops-cicd").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,33}", slug):
        problems.append(
            "LM_OPS_APPROVAL_APP_SLUG must be an App slug, like lm-ops-cicd"
        )

    owner = common["repo"].split("/", 1)[0]
    images = {
        "backend": f"ghcr.io/{owner}/loan-manager-backend",
        "frontend": f"ghcr.io/{owner}/loan-manager-frontend",
    }
    raise_problems(problems)
    return ContainersSettings(
        **common,
        docker_host=docker_host,
        secrets_dir=secrets_dir,
        backup_dir=backup_dir,
        backups_kept=backups_kept,
        ready_timeout_s=ready_timeout_s,
        approval_app_slug=slug,
        images=images,
    )
