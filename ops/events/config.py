"""Settings for the webhook receiver and the dispatcher (one env file, events.env).

  LM_OPS_EVENTS_HOST, LM_OPS_EVENTS_PORT   receiver; default 127.0.0.1:18110
  LM_OPS_EVENTS_SECRET_FILE                webhook secret (mode 600);
                                           default ~/.config/lm-ops/webhook.secret
  LM_OPS_EVENTS_WORKFLOWS                  workflows whose runs become events;
                                           default .github/workflows/ci.yml
  LM_OPS_EVENTS_REVIEW_AGENT_ENV           env file the review agent runs with
  LM_OPS_EVENTS_INCIDENT_AGENT_ENV         env file the incident agent runs with
  LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV       env file the deployment agent runs with
  LM_OPS_EVENTS_POLLER_ENV                 env file the poller runs with
  LM_OPS_EVENTS_POLL_EVERY_S               default 120 (at least 30)
  LM_OPS_EVENTS_METRICS_EXPORTER_ENV       env file the metrics exporter runs with
  LM_OPS_EVENTS_EXPORT_EVERY_S             default 300 (60 to 3600)
  LM_OPS_EVENTS_MONITORING_AGENT_ENV       env file the monitoring agent runs with
  LM_OPS_EVENTS_MONITOR_EVERY_S            default 300 (60 to 3600)
  LM_OPS_EVENTS_CLEANUP_EVERY_S            default 604800, once a week (3600 to
                                           2592000): the deployment agent's
                                           stale-branch cleanup (item 14b)
  LM_OPS_EVENTS_DRIFT_EVERY_S              default 3600 (900 to 86400): drift
                                           checks and platform plans (item 15b)
  LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE      Healthchecks.io ping URL (mode 600):
                                           each monitoring run reports its exit
                                           status there; unset = no heartbeat
  LM_OPS_EVENTS_HANDLER_TIMEOUT_S          default 600 per agent run
  LM_OPS_REPO, LM_OPS_DEFAULT_BRANCH       default cmalili/loan-manager, master
  LM_OPS_AUDIT_DIR, LM_OPS_LOG_LEVEL       as for the servers
  LM_OPS_STORE_*                           the ops store (ops/common/store.py)

A handler whose env file isn't set is off: its events are recorded and
skipped, so the event log still shows what would have run. The env files hold
paths only; the dispatcher never reads an agent's key.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ops.common.settings import private_file_problem, raise_problems
from ops.common.store import StoreSettings, store_settings
from ops.events.model import DEFAULT_WORKFLOWS

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_WORKFLOW = re.compile(r"^\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml$")
HANDLER_SETTINGS = {
    "review-agent": "LM_OPS_EVENTS_REVIEW_AGENT_ENV",
    "incident-agent": "LM_OPS_EVENTS_INCIDENT_AGENT_ENV",
    "deployment-agent": "LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV",
    "poller": "LM_OPS_EVENTS_POLLER_ENV",
    "metrics-exporter": "LM_OPS_EVENTS_METRICS_EXPORTER_ENV",
    "monitoring-agent": "LM_OPS_EVENTS_MONITORING_AGENT_ENV",
}


@dataclass(frozen=True)
class EventsSettings:
    host: str
    port: int
    secret_file: Path
    repo: str
    default_branch: str
    workflows: tuple[str, ...]
    handler_envs: dict[str, Path | None]
    poll_every_s: int
    handler_timeout_s: int
    audit_dir: Path
    log_level: str
    store: StoreSettings
    export_every_s: int = 300
    monitor_every_s: int = 300
    cleanup_every_s: int = 7 * 86400
    drift_every_s: int = 3600
    healthchecks_url_file: Path | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


def _number(
    env: Mapping[str, str],
    name: str,
    default: int,
    low: int,
    high: int,
    problems: list[str],
) -> int:
    value = env.get(name, str(default))
    if not re.fullmatch(r"\d+", value) or not low <= int(value) <= high:
        problems.append(f"{name} must be a whole number from {low} to {high}")
        return default
    return int(value)


def read_ping_url(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip()


def _ping_file(env: Mapping[str, str], problems: list[str]) -> Path | None:
    """The Healthchecks.io ping URL's file: owner-only, holding one https URL."""
    value = env.get("LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE")
    if not value:
        return None
    path = Path(value).expanduser()
    name = "LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE"
    if not path.is_file():
        problems.append(f"{name}: {path} doesn't exist")
    elif problem := private_file_problem(path, name):
        problems.append(problem)
    elif not re.fullmatch(
        r"https://[A-Za-z0-9.-]+/[A-Za-z0-9/_-]+", read_ping_url(path)
    ):
        problems.append(
            f"{path} should hold the check's ping URL, like https://hc-ping.com/<uuid>"
        )
    return path


def load_events_settings(env: Mapping[str, str]) -> EventsSettings:
    problems: list[str] = []

    def path(name: str, default: str | None = None) -> Path | None:
        value = env.get(name) or default
        return Path(value).expanduser() if value else None

    host = env.get("LM_OPS_EVENTS_HOST", "127.0.0.1")
    try:
        if not ipaddress.ip_address(host).is_loopback:
            problems.append(
                "LM_OPS_EVENTS_HOST: the receiver listens on this machine only; "
                "the relay (gh webhook forward) delivers to it here"
            )
    except ValueError:
        problems.append("LM_OPS_EVENTS_HOST must be an IP address such as 127.0.0.1")
    port = _number(env, "LM_OPS_EVENTS_PORT", 18110, 1024, 65535, problems)
    repo = env.get("LM_OPS_REPO", "cmalili/loan-manager")
    if not _REPO.match(repo):
        problems.append(f"LM_OPS_REPO={repo}: expected owner/name")
    workflows = tuple(
        w.strip()
        for w in env.get("LM_OPS_EVENTS_WORKFLOWS", ",".join(DEFAULT_WORKFLOWS)).split(
            ","
        )
        if w.strip()
    )
    bad = [w for w in workflows if not _WORKFLOW.match(w)]
    if bad:
        problems.append(
            f"LM_OPS_EVENTS_WORKFLOWS: {', '.join(bad)} isn't a workflow file path"
        )
    handler_envs = {
        handler: path(setting) for handler, setting in HANDLER_SETTINGS.items()
    }
    for handler, file in handler_envs.items():
        if file is not None and not file.is_file():
            problems.append(f"{HANDLER_SETTINGS[handler]}: {file} doesn't exist")
    log_level = env.get("LM_OPS_LOG_LEVEL", "info").lower()
    if log_level not in ("debug", "info", "warning", "error"):
        problems.append("LM_OPS_LOG_LEVEL must be debug, info, warning or error")
    settings = EventsSettings(
        host=host,
        port=port,
        secret_file=path("LM_OPS_EVENTS_SECRET_FILE", "~/.config/lm-ops/webhook.secret")
        or Path(),
        repo=repo,
        default_branch=env.get("LM_OPS_DEFAULT_BRANCH", "master"),
        workflows=workflows,
        handler_envs=handler_envs,
        poll_every_s=_number(
            env, "LM_OPS_EVENTS_POLL_EVERY_S", 120, 30, 3600, problems
        ),
        handler_timeout_s=_number(
            env, "LM_OPS_EVENTS_HANDLER_TIMEOUT_S", 600, 30, 3600, problems
        ),
        export_every_s=_number(
            env, "LM_OPS_EVENTS_EXPORT_EVERY_S", 300, 60, 3600, problems
        ),
        monitor_every_s=_number(
            env, "LM_OPS_EVENTS_MONITOR_EVERY_S", 300, 60, 3600, problems
        ),
        cleanup_every_s=_number(
            env, "LM_OPS_EVENTS_CLEANUP_EVERY_S", 7 * 86400, 3600, 30 * 86400, problems
        ),
        drift_every_s=_number(
            env, "LM_OPS_EVENTS_DRIFT_EVERY_S", 3600, 900, 86400, problems
        ),
        healthchecks_url_file=_ping_file(env, problems),
        audit_dir=path("LM_OPS_AUDIT_DIR", "~/.local/state/lm-ops/audit") or Path(),
        log_level=log_level,
        store=store_settings(env, problems),
    )
    raise_problems(problems)
    return settings
