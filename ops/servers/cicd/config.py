"""Settings for the `cicd` server, from environment variables, checked at startup.

Settings hold file paths, never secrets: the GitHub App's private key and the
identities live in files that only the `lmops` user can read. A bad setting
stops the server at startup with a list of every problem found.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ops.common.settings import (  # noqa: F401 - re-exported for the server and tests
    DEFAULT_POLICY_FILE,
    ConfigError,
    ServerSettings,
    parse_env_file,
    private_file_problem,
    raise_problems,
    server_settings,
)

# Permissions requested for each installation token, by scope; the App may
# hold more, a token never does. Reads never carry write permissions.
CICD_PERMISSIONS = {
    "read": {
        "actions": "read",
        "contents": "read",
        "pull_requests": "read",
        "metadata": "read",
    },
    # Reruns, cancels and workflow dispatches; escalation issues (item 5).
    "write": {
        "actions": "write",
        "issues": "write",
        "contents": "read",
        "metadata": "read",
    },
}


@dataclass(frozen=True)
class CicdSettings(ServerSettings):
    images: tuple[str, ...] = ()


def load_settings(env: Mapping[str, str]) -> CicdSettings:
    problems: list[str] = []
    common = server_settings(env, "cicd", 18101, problems)
    images = tuple(
        i.strip()
        for i in env.get(
            "LM_OPS_IMAGES", "loan-manager-backend,loan-manager-frontend"
        ).split(",")
        if i.strip()
    )
    raise_problems(problems)
    return CicdSettings(**common, images=images)
