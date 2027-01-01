"""Agent settings, from an env file (and LM_OPS_* variables), checked at startup.

Like the servers' settings, these hold paths, never secrets: the agent's key
and the model API key live in files only their owner can read.

  LM_OPS_AGENT_IDENTITY     identity name, e.g. incident-agent-staging
  LM_OPS_AGENT_KEY_FILE     its lm-ops key (mode 600)
  LM_OPS_CICD_URL           default http://127.0.0.1:18101/mcp
  LM_OPS_GIT_URL            default http://127.0.0.1:18102/mcp
  LM_OPS_CONTAINERS_URL     default http://127.0.0.1:18104/mcp
  LM_OPS_MONITORING_URL     default http://127.0.0.1:18103/mcp
  LM_OPS_IAC_URL            default http://127.0.0.1:18105/mcp
  LM_OPS_CICD_TIMEOUT_S     default 120: how long to wait for one answer
  LM_OPS_GIT_TIMEOUT_S      default 120
  LM_OPS_CONTAINERS_TIMEOUT_S  default 120
  LM_OPS_MONITORING_TIMEOUT_S  default 120
  LM_OPS_IAC_TIMEOUT_S      default 400: one answer can take two Terraform plans
  LM_OPS_DEPLOY_WAIT_S      default 420: how long the deployment agent follows
                            a deployment before reporting it still running
  LM_OPS_MONITOR_DIGEST_HOUR  default 8: the monitoring agent's daily digest
                            goes out at the first run after this hour
                            (local time)
  LM_OPS_MONITOR_REMIND_AFTER_H  default 4: remind Christopher of an approval
                            still waiting after this many hours
  LM_OPS_INCIDENT_CLEAR_WAIT_S  default 90: once staging is back, how long the
                            incident agent waits for Prometheus to clear the
                            alerts before it leaves the incident to the
                            monitoring agent's "Cleared" entry (0: no wait)
  LM_OPS_CLEANUP_KEEP       branches the deployment agent's weekly cleanup never
                            proposes, comma-separated, * and ? allowed
                            (e.g. "test/keep-*,release/*"; item 14b)
  LM_OPS_MODEL              default gpt-6.1-terra
  LM_OPS_REASONING_EFFORT   default low ("default": let the model decide)
  LM_OPS_OPENAI_KEY_FILE    model API key (mode 600); unset = rules only, no AI
  LM_OPS_OPENAI_URL         default https://api.openai.com/v1
  LM_OPS_MODEL_PRICES       "input,cached,output" USD per million tokens, for
                            a model this file doesn't know
  LM_OPS_WEEKLY_CAP_USD     default 3 (rolling 7 days, all agents of this user)
  LM_OPS_RUN_CAP_USD        default 0.50 (one job)
  LM_OPS_SPEND_LEDGER       default ~/.local/state/lm-ops/model-spend.jsonl
  LM_OPS_MAX_MODEL_STEPS    default 8 (model calls per job)
  LM_OPS_MAX_OUTPUT_TOKENS  default 4000 (per model call, reasoning included)
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from ops.agents.spend import KNOWN_PRICES, Prices
from ops.common.keys import IDENTITY_NAME
from ops.common.settings import ConfigError, private_file_problem

DEFAULT_MODEL = "gpt-6.1-terra"
KEEP_PATTERN = re.compile(r"^[A-Za-z0-9._/*?-]{1,100}$")
# "default" sends no reasoning setting, for models that don't accept one.
EFFORTS = ("default", "none", "minimal", "low", "medium", "high")


@dataclass(frozen=True)
class AgentSettings:
    identity: str
    key_file: Path
    cicd_url: str
    model: str
    reasoning_effort: str
    openai_key_file: Path | None
    openai_url: str
    prices: Prices
    weekly_cap_usd: Decimal
    run_cap_usd: Decimal
    ledger_file: Path
    max_steps: int
    max_output_tokens: int
    git_url: str = "http://127.0.0.1:18102/mcp"
    cicd_timeout_s: int = 120
    git_timeout_s: int = 120
    containers_url: str = "http://127.0.0.1:18104/mcp"
    containers_timeout_s: int = 120
    deploy_wait_s: int = 420
    monitoring_url: str = "http://127.0.0.1:18103/mcp"
    monitoring_timeout_s: int = 120
    digest_hour: int = 8
    remind_after_h: int = 4
    incident_clear_wait_s: int = 90
    cleanup_keep: tuple[str, ...] = ()
    iac_url: str = "http://127.0.0.1:18105/mcp"
    iac_timeout_s: int = 400

    @property
    def ai_enabled(self) -> bool:
        return self.openai_key_file is not None


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _usd(value: str, name: str, problems: list[str]) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        problems.append(f"{name} must be an amount in USD, like 3 or 0.50")
        return Decimal(0)
    if not Decimal(0) < amount <= Decimal(100):
        problems.append(f"{name} must be more than 0 and at most 100 (USD)")
    return amount


def _int(value: str, name: str, low: int, high: int, problems: list[str]) -> int:
    if not re.fullmatch(r"\d+", value) or not low <= int(value) <= high:
        problems.append(f"{name} must be a whole number from {low} to {high}")
        return low
    return int(value)


def load_agent_settings(
    env: Mapping[str, str], *, home: Path | None = None
) -> AgentSettings:
    """Every problem is collected, so one run of --check lists them all."""
    problems: list[str] = []
    home = home or Path.home()

    def path(name: str, default: str | None = None) -> Path | None:
        value = env.get(name, default)
        return Path(value).expanduser() if value else None

    identity = env.get("LM_OPS_AGENT_IDENTITY", "")
    if not IDENTITY_NAME.match(identity):
        problems.append(
            "LM_OPS_AGENT_IDENTITY must be an identity name, like incident-agent-staging"
        )

    key_file = path("LM_OPS_AGENT_KEY_FILE")
    if key_file is None:
        problems.append("LM_OPS_AGENT_KEY_FILE is required (the agent's lm-ops key)")
    elif problem := private_file_problem(key_file, "LM_OPS_AGENT_KEY_FILE"):
        problems.append(problem)

    def server_url(name: str, default: str) -> str:
        url = env.get(name, default)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            problems.append(f"{name} must be a URL, like {default}")
        elif parts.scheme == "http" and not _loopback(parts.hostname):
            # The key travels in a header: plain HTTP only on this machine.
            problems.append(f"{name} may use http only on this machine (127.0.0.1)")
        return url

    cicd_url = server_url("LM_OPS_CICD_URL", "http://127.0.0.1:18101/mcp")
    git_url = server_url("LM_OPS_GIT_URL", "http://127.0.0.1:18102/mcp")
    containers_url = server_url("LM_OPS_CONTAINERS_URL", "http://127.0.0.1:18104/mcp")
    monitoring_url = server_url("LM_OPS_MONITORING_URL", "http://127.0.0.1:18103/mcp")
    iac_url = server_url("LM_OPS_IAC_URL", "http://127.0.0.1:18105/mcp")

    model = env.get("LM_OPS_MODEL", DEFAULT_MODEL)
    effort = env.get("LM_OPS_REASONING_EFFORT", "low")
    if effort not in EFFORTS:
        problems.append(f"LM_OPS_REASONING_EFFORT must be one of {', '.join(EFFORTS)}")

    openai_key_file = path("LM_OPS_OPENAI_KEY_FILE")
    if openai_key_file is not None and (
        problem := private_file_problem(openai_key_file, "LM_OPS_OPENAI_KEY_FILE")
    ):
        problems.append(problem)
    openai_url = env.get("LM_OPS_OPENAI_URL", "https://api.openai.com/v1").rstrip("/")
    if urlsplit(openai_url).scheme != "https":
        problems.append("LM_OPS_OPENAI_URL must use https")

    prices = KNOWN_PRICES.get(model)
    if "LM_OPS_MODEL_PRICES" in env:
        try:
            values = [Decimal(v) for v in env["LM_OPS_MODEL_PRICES"].split(",")]
            if len(values) != 3 or min(values) < 0:
                raise InvalidOperation
            prices = Prices(*values)
        except InvalidOperation:
            problems.append(
                "LM_OPS_MODEL_PRICES must be three amounts: input,cached,output"
            )
    if prices is None and openai_key_file is not None:
        # Without prices the spending cap can't be enforced: refuse to start.
        problems.append(
            f"No prices known for model {model}; set LM_OPS_MODEL_PRICES "
            "(USD per million tokens: input,cached,output)"
        )
    if prices is None:
        prices = Prices(Decimal(0), Decimal(0), Decimal(0))  # AI off: never used

    weekly = _usd(
        env.get("LM_OPS_WEEKLY_CAP_USD", "3"), "LM_OPS_WEEKLY_CAP_USD", problems
    )
    per_run = _usd(
        env.get("LM_OPS_RUN_CAP_USD", "0.50"), "LM_OPS_RUN_CAP_USD", problems
    )
    ledger = (
        path("LM_OPS_SPEND_LEDGER") or home / ".local/state/lm-ops/model-spend.jsonl"
    )
    steps = _int(
        env.get("LM_OPS_MAX_MODEL_STEPS", "8"),
        "LM_OPS_MAX_MODEL_STEPS",
        1,
        20,
        problems,
    )
    tokens = _int(
        env.get("LM_OPS_MAX_OUTPUT_TOKENS", "4000"),
        "LM_OPS_MAX_OUTPUT_TOKENS",
        256,
        32000,
        problems,
    )
    # Client configuration per server: how long to wait for one answer.
    timeouts = {
        server: _int(
            env.get(f"LM_OPS_{server.upper()}_TIMEOUT_S", default),
            f"LM_OPS_{server.upper()}_TIMEOUT_S",
            5,
            600,
            problems,
        )
        for server, default in (
            ("cicd", "120"),
            ("git", "120"),
            ("containers", "120"),
            ("monitoring", "120"),
            ("iac", "400"),
        )
    }
    # The dispatcher gives a handler 600 s by default (LM_OPS_EVENTS_HANDLER_TIMEOUT_S).
    deploy_wait = _int(
        env.get("LM_OPS_DEPLOY_WAIT_S", "420"),
        "LM_OPS_DEPLOY_WAIT_S",
        30,
        3000,
        problems,
    )

    digest_hour = _int(
        env.get("LM_OPS_MONITOR_DIGEST_HOUR", "8"),
        "LM_OPS_MONITOR_DIGEST_HOUR",
        0,
        23,
        problems,
    )
    remind_after = _int(
        env.get("LM_OPS_MONITOR_REMIND_AFTER_H", "4"),
        "LM_OPS_MONITOR_REMIND_AFTER_H",
        1,
        23,
        problems,
    )
    # Inside the dispatcher's 600 s per handler, after a restart or two.
    clear_wait = _int(
        env.get("LM_OPS_INCIDENT_CLEAR_WAIT_S", "90"),
        "LM_OPS_INCIDENT_CLEAR_WAIT_S",
        0,
        600,
        problems,
    )

    keep = tuple(
        pattern.strip()
        for pattern in env.get("LM_OPS_CLEANUP_KEEP", "").split(",")
        if pattern.strip()
    )
    for pattern in keep:
        if not KEEP_PATTERN.match(pattern):
            problems.append(
                f"LM_OPS_CLEANUP_KEEP: {pattern!r} isn't a branch name pattern "
                "(letters, digits, . _ / - and the wildcards * ?)"
            )

    if problems:
        raise ConfigError("Agent settings have problems:\n- " + "\n- ".join(problems))
    assert key_file is not None
    return AgentSettings(
        identity=identity,
        key_file=key_file,
        cicd_url=cicd_url,
        model=model,
        reasoning_effort=effort,
        openai_key_file=openai_key_file,
        openai_url=openai_url,
        prices=prices,
        weekly_cap_usd=weekly,
        run_cap_usd=per_run,
        ledger_file=ledger,
        max_steps=steps,
        max_output_tokens=tokens,
        git_url=git_url,
        cicd_timeout_s=timeouts["cicd"],
        git_timeout_s=timeouts["git"],
        containers_url=containers_url,
        containers_timeout_s=timeouts["containers"],
        deploy_wait_s=deploy_wait,
        monitoring_url=monitoring_url,
        monitoring_timeout_s=timeouts["monitoring"],
        digest_hour=digest_hour,
        remind_after_h=remind_after,
        incident_clear_wait_s=clear_wait,
        cleanup_keep=keep,
        iac_url=iac_url,
        iac_timeout_s=timeouts["iac"],
    )


def read_model_key(path: Path) -> str:
    """The model API key; the file was checked by load_agent_settings."""
    key = path.read_text(encoding="utf-8").strip()
    if not key or any(c.isspace() for c in key):
        raise ConfigError(f"{path} should hold one API key on one line")
    return key
