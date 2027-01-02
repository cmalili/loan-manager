"""What an agent does when a server is slow, failing or gone (item 16a).

Lessons: MCP Client Configuration and Connection Management (timeouts,
retries, circuit breakers, health checks) and Performance Optimization and
Monitoring (graceful degradation). Design decisions D98 to D103.

- Time limits per tool: a quick read that hangs is given up after a minute,
  a Terraform plan may take several (`answer_limit`).
- Retries wait a random time that grows with each attempt (`RetryPolicy`), so
  agents that failed together don't come back together.
- One circuit breaker per server (`CircuitBreaker`). After 4 failures in a row
  the circuit opens: calls are refused at once, without waiting for timeouts.
  When the pause is over, one cheap health check decides whether calls may try
  again. The pause doubles each time, from 30 seconds to 2 minutes.

Every agent job is its own process, so a breaker in memory would forget what
the last job learned. Its state is a small file per server, shared by every
agent, the poller, the exporter and the dispatcher. It holds addresses, times
and error messages, never keys. If the file can't be used, the breaker keeps
its state in memory: broken bookkeeping must not stop the work.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import random
import re
import ssl
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2

logger = logging.getLogger(__name__)

# ---- time limits -----------------------------------------------------------------

READ_LIMIT_S = 60.0
# Reads that take longer on purpose: many GitHub requests, or Terraform.
SLOW_READS_S: dict[str, float] = {
    "analyze_failure": 120,
    "analyze_pr_security": 120,
    "check_health": 120,
    "get_ci_metrics": 120,
    "get_repo_health": 120,
    "list_stale_branches": 120,
    "plan_deploy": 120,
    "check_drift": 600,
}


def answer_limit(tool: str, *, read_only: bool, longest_s: float) -> float:
    """How long to wait for one answer: never longer than the agent's setting
    for that server. A write always gets all of it, because giving up on a
    write leaves nobody knowing whether it ran."""
    if not read_only:
        return longest_s
    return min(longest_s, SLOW_READS_S.get(tool, READ_LIMIT_S))


# ---- retries ---------------------------------------------------------------------


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff with full jitter."""

    attempts: int = 4
    base_s: float = 0.5
    cap_s: float = 8.0
    # A server that asks for a longer wait than this (GitHub's rate limit)
    # gets no retry: the job reports it, and the queue tries again later.
    longest_wait_s: float = 30.0

    def delay(
        self, attempt: int, *, pick: Callable[[float, float], float] = random.uniform
    ) -> float:
        """The wait after failed attempt number `attempt` (1, 2, ...)."""
        return pick(0.0, min(self.cap_s, self.base_s * 2 ** (attempt - 1)))


# ---- the circuit breaker ---------------------------------------------------------

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half-open"
FAILURES_TO_OPEN = 4
FIRST_PAUSE_S = 30.0
LONGEST_PAUSE_S = 120.0
# Failures further apart than this aren't "in a row".
STREAK_S = 600.0
# While one process checks the server's health, the others keep being refused.
CHECK_LEASE_S = 10.0
HEALTH_TIMEOUT_S = 3.0
MESSAGE_CHARS = 200


@dataclass(frozen=True)
class Circuit:
    """One server's state, as stored."""

    url: str
    state: str = CLOSED
    failures: int = 0  # in a row
    opened: int = 0  # times opened since the server last worked
    down_since: float | None = None  # first failure of the streak
    failed_at: float | None = None
    retry_at: float | None = None
    error: str | None = None
    recovered_at: float | None = None
    last_outage_s: float | None = None


class CircuitOpen(Exception):
    def __init__(self, circuit: Circuit, wait_s: float) -> None:
        super().__init__(circuit.error or "the server isn't answering")
        self.circuit, self.wait_s = circuit, wait_s


def connections_dir() -> Path:
    """Where the breakers' files are. The dispatcher passes its own folder to
    the agents it starts, so they all look at the same ones."""
    return Path(
        os.environ.get("LM_OPS_CONNECTIONS_DIR") or "~/.local/state/lm-ops/connections"
    ).expanduser()


# The servers' usual ports (docs/ops/design.md, section 9), to name them in messages.
PORTS = {
    18101: "cicd",
    18102: "git",
    18103: "monitoring",
    18104: "containers",
    18105: "iac",
}


def server_name(url: str) -> str:
    parts = urlsplit(url)
    return PORTS.get(parts.port or 0) or parts.netloc


def _file_name(url: str) -> str:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return re.sub(r"[^A-Za-z0-9.-]", "_", f"{parts.hostname}-{port}") + ".json"


class CircuitBreaker:
    def __init__(
        self,
        url: str,
        *,
        folder: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """`folder` None keeps the state in memory (tests, or no usable disk)."""
        self.url = url
        self._path = folder / _file_name(url) if folder is not None else None
        self._clock = clock
        self._memory = Circuit(url)

    # ---- storage ---------------------------------------------------------------

    def read(self) -> Circuit:
        if self._path is None:
            return self._memory
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return _circuit(data, self.url)
        except FileNotFoundError:
            return Circuit(self.url)
        except (OSError, ValueError, TypeError) as err:
            logger.warning("Ignoring %s (%s)", self._path, type(err).__name__)
            return Circuit(self.url)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        if self._path is None:
            yield
            return
        fd = None
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self._path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as err:
            logger.warning("Circuit for %s: memory only (%s)", self.url, err)
            self._memory, self._path = self.read(), None
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)  # which releases the lock

    def _write(self, circuit: Circuit) -> Circuit:
        self._memory = circuit
        if self._path is not None:
            tmp = self._path.with_suffix(".tmp")
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump(asdict(circuit), out, indent=2, sort_keys=True)
                os.replace(tmp, self._path)
            except OSError as err:
                logger.warning("Circuit for %s: memory only (%s)", self.url, err)
                self._path = None
        return circuit

    # ---- what happened -----------------------------------------------------------

    def admit(self) -> bool:
        """May a call go out? False: yes, straight away. True: check the
        server's health first (this caller, and nobody else for now). Raises
        `CircuitOpen` while the pause lasts."""
        if self.read().state != OPEN:
            return False
        with self._locked():
            circuit, now = self.read(), self._clock()
            if circuit.state != OPEN:
                return False
            # A pause never ends later than the longest one from now: the
            # clock may have been wrong when it was written.
            wait = min((circuit.retry_at or now) - now, LONGEST_PAUSE_S)
            if wait > 0:
                raise CircuitOpen(circuit, wait)
            self._write(replace(circuit, retry_at=now + CHECK_LEASE_S))
            return True

    def failed(self, error: str) -> Circuit:
        """A call got no proper answer."""
        with self._locked():
            circuit, now = self.read(), self._clock()
            same_streak = (
                circuit.failed_at is not None and now - circuit.failed_at <= STREAK_S
            )
            if circuit.state == CLOSED and not same_streak:
                circuit = replace(circuit, failures=0, down_since=None)
            circuit = replace(
                circuit,
                failures=circuit.failures + 1,
                down_since=circuit.down_since or now,
                failed_at=now,
                error=error[:MESSAGE_CHARS],
            )
            if circuit.state == HALF_OPEN or (
                circuit.state == CLOSED and circuit.failures >= FAILURES_TO_OPEN
            ):
                circuit = self._opened(circuit, now)
            return self._write(circuit)

    def _opened(self, circuit: Circuit, now: float) -> Circuit:
        pause = min(LONGEST_PAUSE_S, FIRST_PAUSE_S * 2 ** min(circuit.opened, 10))
        logger.warning(
            "Circuit for %s opened after %d failures (%s). Next check in %d s.",
            server_name(self.url),
            circuit.failures,
            circuit.error,
            pause,
        )
        return replace(
            circuit, state=OPEN, opened=circuit.opened + 1, retry_at=now + pause
        )

    def worked(self) -> None:
        """The server gave an answer (a refusal is an answer too)."""
        circuit = self.read()
        if circuit.state == CLOSED and not circuit.failures:
            return  # the usual case: nothing to write
        with self._locked():
            circuit, now = self.read(), self._clock()
            was_open = circuit.opened > 0
            self._write(
                Circuit(
                    self.url,
                    error=circuit.error,
                    failed_at=circuit.failed_at,
                    recovered_at=now if was_open else circuit.recovered_at,
                    last_outage_s=round(now - circuit.down_since, 1)
                    if was_open and circuit.down_since
                    else circuit.last_outage_s,
                )
            )
            if was_open:
                logger.warning(
                    "Circuit for %s closed: it works again.", server_name(self.url)
                )

    def checked(self, healthy: bool, error: str = "") -> Circuit:
        """A health check's result. Healthy lets calls try again: the first
        failure opens the circuit again, the first answer closes it."""
        with self._locked():
            circuit, now = self.read(), self._clock()
            if healthy:
                if circuit.state == OPEN:
                    circuit = self._write(replace(circuit, state=HALF_OPEN))
                return circuit
            if circuit.state == OPEN:
                circuit = replace(
                    circuit,
                    failures=circuit.failures + 1,
                    failed_at=now,
                    error=error[:MESSAGE_CHARS],
                )
                return self._write(self._opened(circuit, now))
        return self.failed(error)

    def reset(self) -> None:
        """Forget everything (an operator said so)."""
        with self._locked():
            self._write(Circuit(self.url))


def _circuit(data: Any, url: str) -> Circuit:
    known = {f.name for f in fields(Circuit)}
    circuit = Circuit(**{k: v for k, v in dict(data).items() if k in known})
    if circuit.state not in (CLOSED, OPEN, HALF_OPEN):
        raise ValueError("unknown state")
    for name in ("failures", "opened", "down_since", "failed_at", "retry_at"):
        value = getattr(circuit, name)
        if value is not None and not isinstance(value, (int, float)):
            raise TypeError(name)
    return replace(circuit, url=url)


# ---- health checks ---------------------------------------------------------------


@dataclass(frozen=True)
class Health:
    ok: bool
    ms: float
    detail: str
    # What GitHub still allows this server (item 16b): limit, remaining, paused_s.
    github: dict[str, int | None] | None = None


def health_url(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/healthz"


def connection_options(url: str) -> dict[str, Any]:
    """For a plain http server on this machine: no proxy, and no reading of the
    certificate authorities, which took most of the time of opening a session
    (item 16b). The empty context trusts nobody, so https would fail, not pass."""
    parts = urlsplit(url)
    if parts.scheme == "http" and parts.hostname in ("127.0.0.1", "::1", "localhost"):
        return {
            "verify": ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
            "trust_env": False,
        }
    return {}


def health_client(
    transport: httpx2.AsyncBaseTransport | None = None,
    *,
    url: str = "",
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        timeout=HEALTH_TIMEOUT_S, transport=transport, **connection_options(url)
    )


async def check_health(url: str, http: httpx2.AsyncClient) -> Health:
    """GET /healthz: no key, no upstream calls, an answer in 3 seconds or not healthy."""
    started = time.monotonic()
    github = None
    try:
        response = await http.get(health_url(url))
        ok = response.status_code == 200
        detail = "ok" if ok else f"HTTP {response.status_code}"
        if ok:
            github = response.json().get("github")
    except httpx2.ConnectError:
        ok, detail = False, "nothing is listening"
    except httpx2.TimeoutException:
        ok, detail = False, f"no answer in {HEALTH_TIMEOUT_S:.0f} s"
    except Exception as err:  # noqa: BLE001 - whatever it is, that's not healthy
        ok, detail = False, type(err).__name__
    ms = round((time.monotonic() - started) * 1000, 1)
    return Health(ok, ms, detail, github if isinstance(github, dict) else None)


# ---- telling the dispatcher ------------------------------------------------------

# sysexits.h's EX_TEMPFAIL: "try again later". The dispatcher keeps the event
# without counting the attempt (ops/events/dispatcher.py).
SERVER_UNAVAILABLE_EXIT = 75
_unavailable: dict[str, str] = {}


def note_unavailable(url: str, why: str) -> None:
    _unavailable[url] = why


def note_available(url: str) -> None:
    _unavailable.pop(url, None)


def exit_code(code: int) -> int:
    """A failed job's exit code: 75 when one of its servers was unavailable at
    the end, so the event waits for the server and isn't given up."""
    return SERVER_UNAVAILABLE_EXIT if code and _unavailable else code
