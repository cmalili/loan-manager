"""Settings for the `monitoring` server, from environment variables, checked at startup.

Like the other servers it holds file paths, never secrets. Its GitHub App,
lm-ops-monitoring, is installed only on the private incidents repository and
may only read and write issues there (design section 6). The ntfy topic is a
secret (anyone who knows it can read and post), so it is a file readable only
by lmops, like a key.

  LM_OPS_MONITORING_APP_ID, LM_OPS_MONITORING_APP_KEY_FILE   the App
  LM_OPS_MONITORING_INCIDENTS_REPO  default <owner>/loan-manager-incidents (private)
  LM_OPS_MONITORING_APP_SLUG        default lm-ops-monitoring: only issues its
                                    bot opened count as incidents
  LM_OPS_MONITORING_PROMETHEUS_URL  default http://127.0.0.1:19090 (this machine only)
  LM_OPS_MONITORING_GRAFANA_URL     default http://127.0.0.1:13001 (for links)
  LM_OPS_MONITORING_NTFY_URL        default https://ntfy.sh
  LM_OPS_MONITORING_NTFY_TOPIC_FILE default ~/.config/lm-ops/ntfy.topic (mode 600)
  LM_OPS_MONITORING_NTFY_TOKEN_FILE optional access token (mode 600)
  LM_OPS_MONITORING_DEDUPE_MINUTES  default 60: a notification with the same
                                    key isn't sent again within this time
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ops.common.ntfy import topic_problem
from ops.common.settings import (  # noqa: F401 - re-exported for the server and tests
    ConfigError,
    ServerSettings,
    private_file_problem,
    raise_problems,
    server_settings,
)

# lm-ops-monitoring may only touch issues, in the incidents repository.
INCIDENT_PERMISSIONS = {
    "read": {"issues": "read", "metadata": "read"},
    "write": {"issues": "write", "metadata": "read"},
}
RULES_DIR = (
    Path(__file__).resolve().parents[3]
    / "infra"
    / "monitoring"
    / "prometheus"
    / "rules"
)
_REPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,33}$")


@dataclass(frozen=True)
class MonitoringSettings(ServerSettings):
    incidents_repo: str = "cmalili/loan-manager-incidents"
    app_slug: str = "lm-ops-monitoring"
    prometheus_url: str = "http://127.0.0.1:19090"
    grafana_url: str = "http://127.0.0.1:13001"
    ntfy_url: str = "https://ntfy.sh"
    ntfy_topic_file: Path = Path("~/.config/lm-ops/ntfy.topic").expanduser()
    ntfy_token_file: Path | None = None
    dedupe_minutes: int = 60
    rules_dir: Path = RULES_DIR

    @property
    def bot_login(self) -> str:
        """The login GitHub shows for issues and comments the App writes."""
        return f"{self.app_slug}[bot]"


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def read_topic(path: Path) -> str:
    """The ntfy topic from its file (checked by load_settings)."""
    return path.read_text(encoding="utf-8").strip()


def load_settings(env: Mapping[str, str]) -> MonitoringSettings:
    problems: list[str] = []
    common = server_settings(env, "monitoring", 18103, problems)
    owner = str(common["repo"]).split("/", 1)[0]

    incidents_repo = env.get(
        "LM_OPS_MONITORING_INCIDENTS_REPO", f"{owner}/loan-manager-incidents"
    )
    if not _REPO.match(incidents_repo):
        problems.append(
            f"LM_OPS_MONITORING_INCIDENTS_REPO={incidents_repo}: expected owner/name"
        )
    elif incidents_repo.lower() == str(common["repo"]).lower():
        problems.append(
            "LM_OPS_MONITORING_INCIDENTS_REPO must be the private incidents repository, "
            "not the main one (design D10)"
        )

    slug = env.get("LM_OPS_MONITORING_APP_SLUG", "lm-ops-monitoring").strip()
    if not _SLUG.match(slug):
        problems.append(
            "LM_OPS_MONITORING_APP_SLUG must be an App slug, like lm-ops-monitoring"
        )

    def url(name: str, default: str, *, loopback_only: bool) -> str:
        value = env.get(name, default).rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            problems.append(f"{name} must be a URL, like {default}")
        elif loopback_only and not _loopback(parts.hostname):
            problems.append(
                f"{name} must be on this machine (127.0.0.1): Prometheus has no sign-in"
            )
        elif parts.scheme == "http" and not _loopback(parts.hostname):
            problems.append(f"{name} may use http only on this machine")
        return value

    prometheus_url = url(
        "LM_OPS_MONITORING_PROMETHEUS_URL", "http://127.0.0.1:19090", loopback_only=True
    )
    grafana_url = url(
        "LM_OPS_MONITORING_GRAFANA_URL", "http://127.0.0.1:13001", loopback_only=False
    )
    ntfy_url = url("LM_OPS_MONITORING_NTFY_URL", "https://ntfy.sh", loopback_only=False)

    topic_file = Path(
        env.get("LM_OPS_MONITORING_NTFY_TOPIC_FILE", "~/.config/lm-ops/ntfy.topic")
    ).expanduser()
    if not topic_file.exists():
        problems.append(
            f"{topic_file} is missing: the ntfy topic (docs/ops/monitoring-server.md, setup)"
        )
    elif problem := private_file_problem(
        topic_file, "LM_OPS_MONITORING_NTFY_TOPIC_FILE"
    ):
        problems.append(problem)
    elif problem := topic_problem(read_topic(topic_file)):
        problems.append(f"{topic_file}: {problem}")

    token_file: Path | None = None
    if env.get("LM_OPS_MONITORING_NTFY_TOKEN_FILE"):
        token_file = Path(env["LM_OPS_MONITORING_NTFY_TOKEN_FILE"]).expanduser()
        if problem := private_file_problem(
            token_file, "LM_OPS_MONITORING_NTFY_TOKEN_FILE"
        ):
            problems.append(problem)

    dedupe = 60
    try:
        dedupe = int(env.get("LM_OPS_MONITORING_DEDUPE_MINUTES", "60"))
        if not 1 <= dedupe <= 1440:
            raise ValueError
    except ValueError:
        problems.append(
            "LM_OPS_MONITORING_DEDUPE_MINUTES must be a whole number from 1 to 1440"
        )

    rules_dir = Path(
        env.get("LM_OPS_MONITORING_RULES_DIR", str(RULES_DIR))
    ).expanduser()
    if not rules_dir.is_dir():
        problems.append(f"LM_OPS_MONITORING_RULES_DIR: {rules_dir} isn't a folder")

    raise_problems(problems)
    return MonitoringSettings(
        **common,
        incidents_repo=incidents_repo,
        app_slug=slug,
        prometheus_url=prometheus_url,
        grafana_url=grafana_url,
        ntfy_url=ntfy_url,
        ntfy_topic_file=topic_file,
        ntfy_token_file=token_file,
        dedupe_minutes=dedupe,
        rules_dir=rules_dir,
    )
