"""Settings for the `iac` server, from environment variables, checked at startup.

Its GitHub App is lm-ops-reader, the read-only one the containers server uses
too: it checks that the configuration is the one on master, verifies
approvals, and reads the GitHub settings for the governance comparison. This
server can't change them: no credential that could is ever on this account.

  LM_OPS_IAC_APP_ID, LM_OPS_IAC_APP_KEY_FILE   the App (lm-ops-reader)
  LM_OPS_IAC_TERRAFORM         default terraform (on PATH)
  LM_OPS_IAC_DOCKER_HOST       default DOCKER_HOST, then the rootless socket
  LM_OPS_IAC_STATE_FILE        default ~/.local/state/lm-ops/terraform/platform.tfstate
  LM_OPS_IAC_PLANS_KEPT        default 10 (1 to 50) unused plan files
  LM_OPS_IAC_PLAN_TIMEOUT_S    default 180 (30 to 900)
  LM_OPS_IAC_APPLY_TIMEOUT_S   default 900 (60 to 3600)
  LM_OPS_APPROVAL_APP_SLUG     default lm-ops-cicd: only approval runs its bot
                               started count (item 8)
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ops.common.docker import socket_path
from ops.common.settings import (  # noqa: F401 - re-exported for the server and tests
    ConfigError,
    ServerSettings,
    raise_problems,
    server_settings,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
# Workflow runs and their approvals, the staging-approval environment
# (actions); commits (contents); rulesets (metadata).
READER_PERMISSIONS = {
    "read": {"actions": "read", "contents": "read", "metadata": "read"},
}


@dataclass(frozen=True)
class IacSettings(ServerSettings):
    checkout: Path = REPO_ROOT
    terraform: str = "terraform"
    docker_host: str = "unix:///run/user/1000/docker.sock"
    state_file: Path = Path(
        "~/.local/state/lm-ops/terraform/platform.tfstate"
    ).expanduser()
    plans_kept: int = 10
    plan_timeout_s: int = 180
    apply_timeout_s: int = 900
    approval_app_slug: str = "lm-ops-cicd"

    @property
    def platform_dir(self) -> Path:
        return self.checkout / "infra" / "terraform" / "platform"

    @property
    def governance_dir(self) -> Path:
        return self.checkout / "infra" / "terraform" / "governance"

    @property
    def plans_dir(self) -> Path:
        return self.state_file.parent / "plans"

    @property
    def governance_state(self) -> Path:
        """Never written: the comparison starts from no state (D91)."""
        return self.state_file.parent / "governance-compare.tfstate"

    def init_command(self, config: str) -> str:
        """How to initialise a configuration on this account, for error messages."""
        state = self.state_file if config == "platform" else self.governance_state
        return (
            f"terraform -chdir=infra/terraform/{config} init -lockfile=readonly "
            f'-backend-config="path={state}"'
        )


def load_settings(env: Mapping[str, str]) -> IacSettings:
    problems: list[str] = []
    common = server_settings(env, "iac", 18105, problems)

    docker_host = env.get("LM_OPS_IAC_DOCKER_HOST") or env.get("DOCKER_HOST", "")
    if not docker_host:
        docker_host = f"unix:///run/user/{os.getuid()}/docker.sock"
    try:
        socket_path(docker_host)
    except ValueError as err:
        problems.append(f"LM_OPS_IAC_DOCKER_HOST: {err}")

    def number(name: str, default: int, low: int, high: int) -> int:
        try:
            value = int(env.get(name, str(default)))
            if not low <= value <= high:
                raise ValueError
            return value
        except ValueError:
            problems.append(f"{name} must be a whole number from {low} to {high}")
            return default

    plans_kept = number("LM_OPS_IAC_PLANS_KEPT", 10, 1, 50)
    plan_timeout_s = number("LM_OPS_IAC_PLAN_TIMEOUT_S", 180, 30, 900)
    apply_timeout_s = number("LM_OPS_IAC_APPLY_TIMEOUT_S", 900, 60, 3600)

    slug = env.get("LM_OPS_APPROVAL_APP_SLUG", "lm-ops-cicd").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,33}", slug):
        problems.append(
            "LM_OPS_APPROVAL_APP_SLUG must be an App slug, like lm-ops-cicd"
        )
    state_file = Path(
        env.get(
            "LM_OPS_IAC_STATE_FILE", "~/.local/state/lm-ops/terraform/platform.tfstate"
        )
    ).expanduser()
    if REPO_ROOT in state_file.resolve().parents:
        problems.append("LM_OPS_IAC_STATE_FILE must be outside the repository")

    raise_problems(problems)
    return IacSettings(
        **common,
        terraform=env.get("LM_OPS_IAC_TERRAFORM", "terraform"),
        docker_host=docker_host,
        state_file=state_file,
        plans_kept=plans_kept,
        plan_timeout_s=plan_timeout_s,
        apply_timeout_s=apply_timeout_s,
        approval_app_slug=slug,
    )
