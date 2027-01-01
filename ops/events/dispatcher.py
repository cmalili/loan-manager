"""The dispatcher: takes events from the queue and starts the agent for each.

Design section 8, and the lesson MCP Client Configuration and Connection
Management: every agent is an MCP client with its own configuration (an env
file with its identity, key file, server endpoints and timeouts). The
dispatcher only knows which configuration to start each agent with:

- It runs one handler at a time, highest priority first, as a separate
  process: `python -m ops.agents.review --env-file ... --pr 11
  --correlation-id ev-pr-updated-...`. The event's facts become checked
  command-line arguments (numbers only); nothing from GitHub reaches a shell.
- It never reads an agent's key or environment file. The handler's
  environment drops every LM_OPS_* variable, so the env file decides.
- Exit 0 means handled. Exit 75 means a server the agent needs is down: the
  event is held, for up to a day, until it's back (item 16a). Anything else is
  retried after 1 and 5 minutes, then parked for Christopher.
- While the freeze switch is on, it starts only read-only handlers (the
  poller): agent events wait in the queue, and the servers would refuse their
  writes anyway. A handler that fails because of a freeze is put back without
  counting the attempt.
- Timers: it queues a `poll_github` event every LM_OPS_EVENTS_POLL_EVERY_S
  seconds, an `export_metrics` event every LM_OPS_EVENTS_EXPORT_EVERY_S, a
  `monitor_staging` event every LM_OPS_EVENTS_MONITOR_EVERY_S and a
  `clean_branches` event every LM_OPS_EVENTS_CLEANUP_EVERY_S (one per time
  slot, so two dispatchers don't double them; a weekly slot is looked up in the
  store, so a restart doesn't queue the same week twice), and tidies the store
  once an hour. systemd timers take this over in item 17. A writing timer
  queues nothing while frozen, so refused runs don't pile up.
- Heartbeat (item 12b): each monitoring run's exit status goes to the
  Healthchecks.io check in LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE, and so does a
  failure while frozen: Healthchecks tells Christopher when monitoring fails,
  pauses or stops (missing pings, as when the laptop sleeps).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2

import ops
from ops.agents.resilience import SERVER_UNAVAILABLE_EXIT, connections_dir
from ops.common.audit import AuditLog
from ops.common.store import Store, StoreError
from ops.events.config import HANDLER_SETTINGS, EventsSettings, read_ping_url
from ops.events.model import TIMER, TYPES, NewEvent
from ops.events.queue import (
    Event,
    claim,
    enqueue,
    fail,
    finish,
    hold,
    recover,
    release,
    seen,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(ops.__file__).resolve().parent.parent
IDLE_S = 2.0
HOUSEKEEPING_S = 3600
OUTPUT_CHARS = 20_000


@dataclass(frozen=True)
class Handler:
    module: str
    args: Callable[[dict[str, Any]], list[str]]
    writes: bool  # can it change anything? (decides what runs during a freeze)
    retry: bool = True  # a failed poll isn't retried: the next one covers it


def _number(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"event payload has no valid {name}")
    return str(value)


_SHA = re.compile(r"^[0-9a-f]{40}$")
_REQUEST_ID = re.compile(r"^apr-[0-9a-f]{12}$")


def _deploy_args(payload: dict[str, Any]) -> list[str]:
    """master_green: --sha. approval_decided: --sha (or --rollback-to) and
    --request-id, for deploys and rollbacks; --cleanup and --request-id for a
    branch cleanup (item 14b). rollback_requested: --rollback-to and --incident
    (item 13b). clean_branches: --cleanup. plan_platform and the approval of a
    platform plan: --platform (item 15b)."""
    if payload.get("cleanup") is True:  # the weekly timer
        return ["--cleanup"]
    if payload.get("platform") is True:  # the hourly timer (item 15b)
        return ["--platform"]
    if "request_id" in payload:
        action = payload.get("action")
        if action in ("cleanup", "apply"):
            request_id = str(payload["request_id"])
            if not _REQUEST_ID.match(request_id):
                raise ValueError("event payload has no valid request_id")
            mode = "--cleanup" if action == "cleanup" else "--platform"
            return [mode, "--request-id", request_id]
        if action not in ("deploy", "rollback"):
            raise ValueError(
                f"an approval for {action}: nothing for the deployment agent"
            )
        sha, request_id = str(payload.get("sha") or ""), str(payload["request_id"])
        if not (_SHA.match(sha) and _REQUEST_ID.match(request_id)):
            raise ValueError("event payload has no valid sha and request_id")
        flag = "--rollback-to" if action == "rollback" else "--sha"
        return [flag, sha, "--request-id", request_id]
    if "incident" in payload:  # rollback_requested
        sha = str(payload.get("sha") or "")
        if not _SHA.match(sha):
            raise ValueError("event payload has no valid sha")
        return ["--rollback-to", sha, "--incident", _number(payload, "incident")]
    sha = str(payload.get("head_sha") or "")
    if not _SHA.match(sha):
        raise ValueError("event payload has no valid head_sha")
    return ["--sha", sha]


def _incident_args(payload: dict[str, Any]) -> list[str]:
    """run_failed: --run-id. incident_opened and incident_updated: --incident (item 13b)."""
    if "incident" in payload:
        return ["--incident", _number(payload, "incident")]
    return ["--run-id", _number(payload, "run_id")]


HANDLERS: dict[str, Handler] = {
    "review-agent": Handler(
        "ops.agents.review", lambda p: ["--pr", _number(p, "pr")], writes=True
    ),
    "incident-agent": Handler("ops.agents.incident", _incident_args, writes=True),
    "deployment-agent": Handler("ops.agents.deployment", _deploy_args, writes=True),
    "poller": Handler("ops.events.poller", lambda p: [], writes=False, retry=False),
    # Writes only its own metrics files, so it runs during a freeze too:
    # monitoring shouldn't stop when the agents do (item 11b).
    "metrics-exporter": Handler(
        "ops.metrics.exporter", lambda p: [], writes=False, retry=False
    ),
    # Sends notifications, so it stops with the freeze; no retry: the next
    # run, 5 minutes later, covers what this one missed (item 12b).
    "monitoring-agent": Handler(
        "ops.agents.monitoring",
        lambda p: ["--drift"] if p.get("drift") is True else [],
        writes=True,
        retry=False,
    ),
}
# What a timer's event tells its handler to do, where it has several jobs.
TIMER_PAYLOADS = {
    "clean_branches": {"cleanup": True},
    "check_drift": {"drift": True},
    "plan_platform": {"platform": True},
}
# Handlers that may run while the freeze switch is on.
READ_ONLY_TYPES = sorted(
    name for name, t in TYPES.items() if t.handler and not HANDLERS[t.handler].writes
)


def summarize(stdout: str, stderr: str, code: int) -> str:
    """A short outcome from the handler's --json report (or its last lines)."""
    try:
        report = json.loads(stdout)
    except ValueError:
        report = None
    if isinstance(report, dict):
        if "summary" in report:
            return str(report["summary"])
        parts = [str(report.get("decision") or "no decision")]
        for action in report.get("actions") or []:
            parts.append(
                f"{action.get('tool')} {'ok' if action.get('ok') else 'failed'}"
            )
        if report.get("error"):
            parts.append(f"error: {report['error']}")
        return "; ".join(parts)
    lines = [line for line in (stderr or stdout).splitlines() if line.strip()]
    return (lines[-1] if lines else f"exit code {code}")[:300]


def handler_env() -> dict[str, str]:
    """The dispatcher's environment minus LM_OPS_*: each env file decides.
    Only the circuit breakers' folder is the same for all (item 16a)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("LM_OPS_")}
    return env | {"LM_OPS_CONNECTIONS_DIR": str(connections_dir())}


class Dispatcher:
    def __init__(
        self,
        settings: EventsSettings,
        store: Store,
        audit: AuditLog,
        *,
        python: str = sys.executable,
        clock: Callable[[], float] = time.time,
        heartbeat_transport: Any = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.audit = audit
        self.python = python
        self.clock = clock
        self.stopping = asyncio.Event()
        self._last_slots: dict[str, int] = {}
        self._last_housekeeping = 0.0
        self._current: asyncio.subprocess.Process | None = None
        self._heartbeat_transport = heartbeat_transport

    # ---- timers --------------------------------------------------------------

    async def timers(self) -> None:
        # A timer whose handler isn't configured queues nothing: no events to
        # skip every few minutes.
        for event_type, handler, every in (
            ("poll_github", "poller", self.settings.poll_every_s),
            ("export_metrics", "metrics-exporter", self.settings.export_every_s),
            ("monitor_staging", "monitoring-agent", self.settings.monitor_every_s),
            ("clean_branches", "deployment-agent", self.settings.cleanup_every_s),
            ("check_drift", "monitoring-agent", self.settings.drift_every_s),
            ("plan_platform", "deployment-agent", self.settings.drift_every_s),
        ):
            if self.settings.handler_envs.get(handler) is None:
                continue
            slot = int(self.clock() // every)
            if slot == self._last_slots.get(event_type):
                continue
            self._last_slots[event_type] = slot
            key = f"timer:{event_type}:{slot}"
            # A slot of an hour or more outlives a dispatcher restart: ask the
            # store whether this one was queued already.
            if every >= 3600 and await seen(self.store, key):
                continue
            if HANDLERS[handler].writes and await self._frozen():
                # It would wait in the queue, one more each slot, and its
                # writes would be refused: queue nothing, say why.
                if event_type == "monitor_staging":
                    await self.heartbeat(
                        1, "paused: the freeze switch is on, so nothing is sent"
                    )
                continue
            await enqueue(
                self.store,
                NewEvent(
                    event_type,
                    key,
                    TIMER,
                    TIMER_PAYLOADS.get(event_type, {}),
                ),
            )
        if self.clock() - self._last_housekeeping >= HOUSEKEEPING_S:
            self._last_housekeeping = self.clock()
            removed = await self.store.housekeeping()
            if any(removed.values()):
                self.audit.write({"event": "housekeeping", **removed})

    # ---- one event -------------------------------------------------------------

    def command(self, event: Event) -> list[str] | str:
        """The handler's command line, or why the event is skipped."""
        kind = TYPES.get(event.type)
        if kind is None:
            # Published by newer code than this dispatcher runs: skip, don't crash.
            return (
                f"unknown event type {event.type}: restart the dispatcher after "
                "`git pull` so it knows the new types"
            )
        if kind.handler is None:
            return f"nothing handles {event.type} yet ({kind.later})"
        env_file = self.settings.handler_envs.get(kind.handler)
        if env_file is None:
            return f"handler {kind.handler} is off ({HANDLER_SETTINGS[kind.handler]} not set)"
        handler = HANDLERS[kind.handler]
        try:
            args = handler.args(event.payload)
        except ValueError as err:
            return str(err)
        return [
            self.python,
            "-m",
            handler.module,
            "--env-file",
            str(env_file),
            *args,
            "--correlation-id",
            event.correlation_id,
            "--json",
        ]

    async def run_handler(self, argv: list[str]) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=REPO_ROOT,
            env=handler_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Its own session: Ctrl+C in the dispatcher's terminal doesn't hit
            # it; stop() sends it SIGTERM and puts the event back.
            start_new_session=True,
        )
        self._current = process
        try:
            out, err = await asyncio.wait_for(
                process.communicate(), timeout=self.settings.handler_timeout_s
            )
        except asyncio.TimeoutError:
            process.kill()
            out, err = await process.communicate()
            return -1, out.decode(errors="replace"), "timed out"
        finally:
            self._current = None
        return (
            process.returncode or 0,
            out.decode(errors="replace")[-OUTPUT_CHARS:],
            err.decode(errors="replace")[-OUTPUT_CHARS:],
        )

    async def handle(self, event: Event) -> str:
        """Run the event's handler; returns the event's new status."""
        label = f"#{event.id} {event.type} {event.key}"
        argv = self.command(event)
        if isinstance(argv, str):
            await finish(self.store, event.id, "skipped", argv)
            self._log("skipped", event, argv)
            return "skipped"
        handler = HANDLERS[TYPES[event.type].handler or ""]
        logger.info("%s -> %s (attempt %s)", label, event.handler, event.attempts)
        self.audit.write(
            {
                "event": "handler_started",
                "event_id": event.id,
                "type": event.type,
                "handler": event.handler,
                "attempt": event.attempts,
                "correlation_id": event.correlation_id,
            }
        )
        started = time.monotonic()
        code, out, err = await self.run_handler(argv)
        outcome = summarize(out, err, code)
        took = round(time.monotonic() - started, 1)
        if event.type == "monitor_staging":
            await self.heartbeat(code, outcome)
        if code == 0:
            await finish(self.store, event.id, "done", outcome)
            status = "done"
        elif self.stopping.is_set():
            await release(self.store, event.id, "dispatcher stopped; will run again")
            status = "queued"
        elif handler.writes and await self._frozen():
            await release(self.store, event.id, f"frozen while running: {outcome}")
            status = "queued"
        elif not handler.retry:
            await finish(self.store, event.id, "done", f"failed: {outcome}")
            status = "done"
        elif code == SERVER_UNAVAILABLE_EXIT:
            outcome = f"waiting for a server: {outcome}"
            status = await hold(self.store, event.id, outcome)
        else:
            status = await fail(self.store, event.id, outcome)
        self._log(status, event, outcome, took=took, code=code)
        return status

    def _log(self, status: str, event: Event, outcome: str, **extra: Any) -> None:
        level = logging.WARNING if status in ("parked",) else logging.INFO
        logger.log(
            level,
            "#%s %s %s -> %s: %s (%s)",
            event.id,
            event.type,
            event.key,
            event.handler or "no handler",
            status,
            outcome,
        )
        self.audit.write(
            {
                "event": "event_" + status,
                "event_id": event.id,
                "type": event.type,
                "key": event.key,
                "handler": event.handler,
                "attempt": event.attempts,
                "outcome": outcome,
                "correlation_id": event.correlation_id,
                **extra,
            }
        )

    async def heartbeat(self, code: int, outcome: str) -> None:
        """Report a monitoring run to Healthchecks.io (threat T14, silent
        failure): its exit status (0 is up, anything else fails the check at
        once) and its summary, which Healthchecks keeps as the ping's body.
        Missing runs, as when the laptop sleeps, fail the check after its
        grace time. Never raises."""
        url_file = self.settings.healthchecks_url_file
        if url_file is None:
            return
        status = code if 0 <= code <= 255 else 1
        ok = False
        try:
            url = read_ping_url(url_file)
            async with httpx2.AsyncClient(
                timeout=10, transport=self._heartbeat_transport
            ) as http:
                response = await http.post(
                    f"{url}/{status}", content=outcome.encode("utf-8")[:10_000]
                )
            ok = response.status_code == 200
            if not ok:
                logger.warning("Healthchecks answered HTTP %s", response.status_code)
        except (OSError, httpx2.HTTPError) as err:
            # The URL is a secret: the error's type only.
            logger.warning("Healthchecks ping failed (%s)", type(err).__name__)
        self.audit.write({"event": "heartbeat", "exit_code": status, "ok": ok})

    async def _frozen(self) -> bool:
        try:
            return (await self.store.freeze_state()).frozen
        except StoreError:
            return True  # can't tell: behave as frozen

    # ---- the loop ---------------------------------------------------------------

    async def step(self) -> bool:
        """Handle at most one event; False when there was nothing to do."""
        await self.timers()
        frozen = await self._frozen()
        event = await claim(self.store, types=READ_ONLY_TYPES if frozen else None)
        if event is None:
            return False
        await self.handle(event)
        return True

    async def run(self) -> None:
        recovered = await recover(self.store)
        if recovered:
            logger.warning(
                "Picked up %d event(s) a stopped dispatcher left running",
                len(recovered),
            )
        self.audit.write({"event": "dispatcher_started", "recovered": recovered})
        while not self.stopping.is_set():
            try:
                busy = await self.step()
            except StoreError as err:
                logger.error("Ops store: %s; trying again in 10 s", err)
                busy = False
                await asyncio.sleep(8)
            if not busy:
                try:
                    await asyncio.wait_for(self.stopping.wait(), timeout=IDLE_S)
                except asyncio.TimeoutError:
                    pass
        self.audit.write({"event": "dispatcher_stopped"})

    def stop(self) -> None:
        """Stop after the current handler (which gets SIGTERM, then is put back)."""
        self.stopping.set()
        if self._current is not None and self._current.returncode is None:
            self._current.send_signal(signal.SIGTERM)
