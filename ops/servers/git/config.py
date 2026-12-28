"""Settings for the `git` server (LM_OPS_GIT_* and the shared LM_OPS_* variables).

LM_OPS_GIT_HOST, LM_OPS_GIT_PORT          default 127.0.0.1:18102
LM_OPS_GIT_APP_ID, LM_OPS_GIT_APP_KEY_FILE   GitHub App lm-ops-git
LM_OPS_GIT_SCANNER_CHECK                  default "Security scanners"
LM_OPS_GIT_REVIEWS_PER_HOUR               default 20 (all PRs together)
LM_OPS_APPROVAL_APP_SLUG                  default lm-ops-cicd: the App whose
                                          approval runs count (item 14a)
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from ops.common.settings import ServerSettings, raise_problems, server_settings

# Permissions requested for each installation token, by scope. Reviews and
# labels need "Pull requests: write"; check runs and their annotations
# (the scanners' findings) need "Checks: read". Item 14a adds two scopes of
# their own, so the review tools keep working before the App has the new
# permissions: branches, commits, merges and tags ("Contents: write"), and
# reading Christopher's approval runs ("Actions: read").
GIT_PERMISSIONS = {
    "read": {
        "contents": "read",
        "pull_requests": "read",
        "checks": "read",
        "metadata": "read",
    },
    "write": {"pull_requests": "write", "contents": "read", "metadata": "read"},
    "operations": {"contents": "write", "pull_requests": "write", "metadata": "read"},
    "approvals": {"actions": "read", "metadata": "read"},
}


@dataclass(frozen=True)
class GitSettings(ServerSettings):
    scanner_check: str = "Security scanners"
    reviews_per_hour: int = 20
    approval_app_slug: str = "lm-ops-cicd"


def load_settings(env: Mapping[str, str]) -> GitSettings:
    problems: list[str] = []
    common = server_settings(env, "git", 18102, problems)
    check = env.get("LM_OPS_GIT_SCANNER_CHECK", "Security scanners").strip()
    if not check:
        problems.append("LM_OPS_GIT_SCANNER_CHECK must name the scanners' CI job")
    per_hour = env.get("LM_OPS_GIT_REVIEWS_PER_HOUR", "20")
    if not re.fullmatch(r"\d+", per_hour) or not 1 <= int(per_hour) <= 200:
        problems.append(
            "LM_OPS_GIT_REVIEWS_PER_HOUR must be a whole number from 1 to 200"
        )
        per_hour = "20"
    slug = env.get("LM_OPS_APPROVAL_APP_SLUG", "lm-ops-cicd").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,33}", slug):
        problems.append(
            "LM_OPS_APPROVAL_APP_SLUG must be an App slug, like lm-ops-cicd"
        )
    raise_problems(problems)
    return GitSettings(
        **common,
        scanner_check=check,
        reviews_per_hour=int(per_hour),
        approval_app_slug=slug,
    )
