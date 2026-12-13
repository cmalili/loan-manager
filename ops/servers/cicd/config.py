"""Settings for the `cicd` server, from environment variables, checked at startup.

Settings hold file paths, never secrets: the GitHub App's private key and the
identities live in files that only the `lmops` user can read. A bad setting
stops the server at startup with a list of every problem found.
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# Requested for each installation token; the App may hold more, the token won't.
CICD_PERMISSIONS = {
    "actions": "read",
    "contents": "read",
    "pull_requests": "read",
    "metadata": "read",
}

# The policy in this checkout, versioned with the code (override for tests).
DEFAULT_POLICY_FILE = Path(__file__).resolve().parents[2] / "policy.yaml"

_REPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class CicdSettings:
    host: str
    port: int
    repo: str
    default_branch: str
    images: tuple[str, ...]
    app_id: int | None
    app_key_file: Path | None
    token_file: Path | None
    identities_file: Path
    policy_file: Path
    audit_dir: Path
    audit_retention_days: int
    log_level: str

    @property
    def owner(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


def parse_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; blank lines and # comments are skipped (systemd's format, simplified)."""
    values = {}
    for number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"{path}:{number}: expected KEY=VALUE")
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def private_file_problem(path: Path, label: str) -> str | None:
    """Why a secret file is unsafe to use, or None if it's fine."""
    try:
        info = path.stat()
    except OSError as err:
        return f"{label}: can't read {path} ({err.strerror})"
    if not stat.S_ISREG(info.st_mode):
        return f"{label}: {path} is not a regular file"
    if info.st_uid != os.getuid():
        return f"{label}: {path} must belong to the user running the server"
    if info.st_mode & 0o077:
        return f"{label}: {path} is readable by other users; run: chmod 600 {path}"
    return None


def load_settings(env: Mapping[str, str]) -> CicdSettings:
    problems: list[str] = []

    def path(name: str, default: str | None = None) -> Path | None:
        value = env.get(name) or default
        return Path(value).expanduser() if value else None

    host = env.get("LM_OPS_CICD_HOST", "127.0.0.1")
    try:
        if not ipaddress.ip_address(host).is_loopback:
            problems.append(
                f"LM_OPS_CICD_HOST={host}: the server listens on a loopback address only"
            )
    except ValueError:
        problems.append(f"LM_OPS_CICD_HOST={host}: use an IP address such as 127.0.0.1")

    port = 0
    try:
        port = int(env.get("LM_OPS_CICD_PORT", "18101"))
        if not 1024 <= port <= 65535:
            raise ValueError
    except ValueError:
        problems.append("LM_OPS_CICD_PORT must be a number from 1024 to 65535")

    repo = env.get("LM_OPS_REPO", "cmalili/loan-manager")
    if not _REPO.match(repo):
        problems.append(f"LM_OPS_REPO={repo}: expected owner/name")

    images = tuple(
        i.strip()
        for i in env.get(
            "LM_OPS_IMAGES", "loan-manager-backend,loan-manager-frontend"
        ).split(",")
        if i.strip()
    )

    app_id: int | None = None
    if env.get("LM_OPS_CICD_APP_ID"):
        try:
            app_id = int(env["LM_OPS_CICD_APP_ID"])
        except ValueError:
            problems.append("LM_OPS_CICD_APP_ID must be the App's numeric ID")
    app_key_file = path("LM_OPS_CICD_APP_KEY_FILE")
    token_file = path("LM_OPS_CICD_TOKEN_FILE")
    if token_file and (app_id or app_key_file):
        problems.append(
            "Set either the GitHub App (LM_OPS_CICD_APP_ID, LM_OPS_CICD_APP_KEY_FILE) or LM_OPS_CICD_TOKEN_FILE, not both"
        )
    elif token_file:
        problem = private_file_problem(token_file, "LM_OPS_CICD_TOKEN_FILE")
        if problem:
            problems.append(problem)
    elif app_id and app_key_file:
        problem = private_file_problem(app_key_file, "LM_OPS_CICD_APP_KEY_FILE")
        if problem:
            problems.append(problem)
    else:
        problems.append(
            "Set LM_OPS_CICD_APP_ID and LM_OPS_CICD_APP_KEY_FILE (the server's GitHub App)"
        )

    identities_file = path("LM_OPS_IDENTITIES_FILE", "~/.config/lm-ops/identities.json")
    assert identities_file is not None
    if not identities_file.is_file():
        problems.append(f"LM_OPS_IDENTITIES_FILE: {identities_file} doesn't exist")

    policy_file = path("LM_OPS_POLICY_FILE", str(DEFAULT_POLICY_FILE))
    assert policy_file is not None
    if not policy_file.is_file():
        problems.append(f"LM_OPS_POLICY_FILE: {policy_file} doesn't exist")

    retention = 0
    try:
        retention = int(env.get("LM_OPS_AUDIT_RETENTION_DAYS", "90"))
        if retention < 1:
            raise ValueError
    except ValueError:
        problems.append(
            "LM_OPS_AUDIT_RETENTION_DAYS must be a whole number of days, 1 or more"
        )

    log_level = env.get("LM_OPS_LOG_LEVEL", "info").lower()
    if log_level not in ("debug", "info", "warning", "error"):
        problems.append("LM_OPS_LOG_LEVEL must be debug, info, warning or error")

    if problems:
        raise ConfigError("Configuration problems:\n- " + "\n- ".join(problems))
    audit_dir = path("LM_OPS_AUDIT_DIR", "~/.local/state/lm-ops/audit")
    assert audit_dir is not None
    return CicdSettings(
        host=host,
        port=port,
        repo=repo,
        default_branch=env.get("LM_OPS_DEFAULT_BRANCH", "master"),
        images=images,
        app_id=app_id,
        app_key_file=app_key_file,
        token_file=token_file,
        identities_file=identities_file,
        policy_file=policy_file,
        audit_dir=audit_dir,
        audit_retention_days=retention,
        log_level=log_level,
    )
