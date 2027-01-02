"""The event system's commands (run as lmops, from ~/loan-manager).

    python -m ops.events [--env-file F] init                 create or upgrade the store's tables
    python -m ops.events [--env-file F] status               store, freeze switch, queue, writes
    python -m ops.events [--env-file F] log [--status parked]  recent events and where each went
    python -m ops.events [--env-file F] freeze on --reason "..."  refuse every write, everywhere
    python -m ops.events [--env-file F] freeze off           allow writes again
    python -m ops.events [--env-file F] freeze status        the switch and its history
    python -m ops.events [--env-file F] requeue ID           give a parked event three more tries
    python -m ops.events [--env-file F] manual --server S --did "..." --why "..."
                                                         record work done by hand while a server was down
    python -m ops.events secret --out FILE                   make a webhook secret file
    python -m ops.events --env-file F receiver               the webhook receiver (127.0.0.1:18110)
    python -m ops.events --env-file F dispatcher             the dispatcher

--env-file (events.env) goes before the command. The store settings default
to the ones in docs/ops/events.md, so the short commands work without it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import secrets
import signal
import sys
from datetime import datetime
from pathlib import Path

from ops.agents.resilience import PORTS
from ops.common.audit import AuditLog, SecurityMonitor
from ops.common.redact import redact
from ops.common.settings import ConfigError, load_env
from ops.common.store import LATEST, Store, StoreError, os_user, status_line
from ops.events.config import EventsSettings, load_events_settings
from ops.events.queue import counts, recent, requeue


def _settings(env_file: Path | None) -> EventsSettings:
    return load_events_settings(load_env(env_file, os.environ))


def _store(settings: EventsSettings, application: str, *, keep: int = 0) -> Store:
    return Store(settings.store, application=f"lm-ops-{application}", keep=keep)


def _when(value: datetime | None) -> str:
    return value.astimezone().strftime("%m-%d %H:%M:%S") if value else "-"


async def cmd_init(store: Store) -> int:
    applied = await store.init()
    print(
        f"Ops store schema {LATEST}: "
        + (f"applied step(s) {applied}." if applied else "already up to date.")
    )
    print(await status_line(store))
    return 0


async def cmd_status(store: Store) -> int:
    print(await status_line(store))
    await store.require_schema()
    queue = await counts(store)
    print(
        "Events: "
        + (
            ", ".join(f"{n} {status}" for status, n in sorted(queue.items()))
            or "none yet"
        )
    )
    async with store.transaction() as cur:
        await cur.execute(
            "SELECT identity, count(*) AS n FROM writes"
            " WHERE at > now() - interval '1 hour' GROUP BY identity ORDER BY n DESC"
        )
        rows = await cur.fetchall()
    print(
        "Writes in the last hour: "
        + (", ".join(f"{r['identity']} {r['n']}" for r in rows) or "none")
    )
    return 0


async def cmd_log(
    store: Store, limit: int, status: str | None, everything: bool = False
) -> int:
    events = await recent(
        store, limit=limit, status=status, hide_quiet_polls=not everything
    )
    if not events:
        print("No events yet." if status is None else f"No {status} events.")
        if not everything:
            print(
                "Quiet polls, metric exports that worked and hourly or 5-minute checks with nothing new are hidden: add --all to see them."
            )
        return 0
    header = f"{'id':>5}  {'received':14}  {'type':12}  {'key':26}  {'source':7}  {'handler':14}  {'status':7}  {'try':>3}  {'dup':>3}  outcome"
    print(header)
    print("-" * len(header))
    for e in reversed(events):
        key = e.key if len(e.key) <= 26 else e.key[:25] + "…"
        outcome = (e.outcome or "").replace("\n", " ")
        print(
            f"{e.id:>5}  {_when(e.received_at):14}  {e.type:12}  {key:26}  {e.source:7}  "
            f"{(e.handler or '-'):14}  {e.status:7}  {e.attempts:>3}  {e.duplicates:>3}  "
            f"{outcome[:90]}"
        )
    if not everything:
        print(
            "Quiet polls, metric exports that worked and hourly or 5-minute checks with nothing new are hidden: add --all to see them."
        )
    print(
        f"Correlation IDs: python -m ops.events log --ids (last: {events[0].correlation_id})"
    )
    return 0


async def cmd_ids(store: Store, limit: int) -> int:
    for e in reversed(await recent(store, limit=limit)):
        print(f"{e.id:>5}  {e.type:12}  {e.correlation_id}")
    return 0


async def cmd_freeze(store: Store, action: str, reason: str | None) -> int:
    if action == "status":
        state = await store.freeze_state()
        print(
            f"Freeze: {'ON' if state.frozen else 'off'} since {_when(state.changed_at)}"
            f" by {state.changed_by} ({state.reason})"
        )
        for row in await store.freeze_history():
            print(
                f"  {_when(row['changed_at'])}  {'on ' if row['frozen'] else 'off'}  "
                f"{row['changed_by']}: {row['reason']}"
            )
        return 0
    if action == "on" and not reason:
        print('Give a reason: freeze on --reason "..."', file=sys.stderr)
        return 2
    state = await store.set_freeze(action == "on", reason or "lifted", os_user())
    print(
        "Writes are FROZEN on every server: each write tool is refused (FROZEN), and "
        "the dispatcher holds agent events."
        if state.frozen
        else "Writes are allowed again. Held events run in priority order."
    )
    return 0


def cmd_manual(settings: EventsSettings, server: str, did: str, why: str) -> int:
    """The record for work done by hand while a server was down (item 16a)."""
    did, why = (redact(" ".join(text.split()))[0][:500] for text in (did, why))
    if len(did) < 3 or len(why) < 3:
        print("Say what you did (--did) and why (--why).", file=sys.stderr)
        return 2
    audit = AuditLog(settings.audit_dir, "manual")
    audit.write(
        {
            "event": "manual_action",
            "identity": os_user(),
            "server": server,
            "did": did,
            "why": why,
        }
    )
    audit.close()
    print(f"Recorded in {audit.path}: {os_user()} did by hand, for {server}: {did}")
    return 0


def cmd_secret(out: Path) -> int:
    path = out.expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"{path} already exists; not overwriting it.", file=sys.stderr)
        return 1
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(secrets.token_hex(32) + "\n")
    print(f"Webhook secret written to {path} (readable only by you).")
    return 0


def cmd_receiver(settings: EventsSettings) -> int:
    import uvicorn

    from ops.events.receiver import build_app, read_secret

    try:
        secret = read_secret(settings)
    except (ValueError, OSError) as err:
        print(err, file=sys.stderr)
        return 2
    store = _store(settings, "receiver", keep=2)
    if problem := store.setup_problem():
        print(f"Ops store: {problem}", file=sys.stderr)
        return 2
    audit = AuditLog(settings.audit_dir, "events-receiver")
    app = build_app(settings, secret, store, audit, SecurityMonitor(audit))
    audit.write({"event": "receiver_started", "repo": settings.repo})
    logging.info(
        "Webhook receiver for %s on %s/github (workflows: %s)",
        settings.repo,
        settings.base_url,
        ", ".join(settings.workflows),
    )
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        access_log=False,
        server_header=False,
    )
    return 0


async def cmd_dispatcher(settings: EventsSettings) -> int:
    from ops.events.dispatcher import Dispatcher

    store = _store(settings, "dispatcher", keep=2)
    await store.require_schema()
    dispatcher = Dispatcher(
        settings, store, AuditLog(settings.audit_dir, "events-dispatcher")
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, dispatcher.stop)
    handlers = ", ".join(
        f"{name} {'on' if path else 'off'}"
        for name, path in settings.handler_envs.items()
    )
    logging.info(
        "Dispatcher for %s: %s; poll every %ss. Ctrl+C stops it after the current event.",
        settings.repo,
        handlers,
        settings.poll_every_s,
    )
    try:
        await dispatcher.run()
    finally:
        await store.aclose()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.events", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--env-file", type=Path, help="events.env (KEY=VALUE settings)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create or upgrade the ops store's tables")
    sub.add_parser("status", help="store, freeze switch, queue and writes")
    log = sub.add_parser("log", help="recent events and where each went")
    log.add_argument("--limit", type=int, default=20)
    log.add_argument(
        "--status", choices=["queued", "running", "done", "skipped", "parked"]
    )
    log.add_argument("--ids", action="store_true", help="show correlation IDs")
    log.add_argument(
        "--all",
        action="store_true",
        help="include quiet polls, exports that worked and quiet monitoring runs",
    )
    freeze = sub.add_parser("freeze", help="the freeze switch")
    freeze.add_argument("action", choices=["on", "off", "status"])
    freeze.add_argument("--reason", help="why (required to freeze)")
    again = sub.add_parser("requeue", help="give a parked event three more tries")
    again.add_argument("event_id", type=int)
    manual = sub.add_parser(
        "manual", help="record what you did by hand while a server was down"
    )
    manual.add_argument("--server", required=True, choices=sorted(PORTS.values()))
    manual.add_argument("--did", required=True, help="what you did")
    manual.add_argument("--why", required=True, help="why it couldn't wait")
    secret = sub.add_parser("secret", help="make a webhook secret file")
    secret.add_argument("--out", type=Path, required=True)
    sub.add_parser("receiver", help="run the webhook receiver")
    sub.add_parser("dispatcher", help="run the dispatcher")
    args = parser.parse_args(argv)

    if args.command == "secret":
        return cmd_secret(args.out)
    try:
        settings = _settings(args.env_file)
    except ConfigError as err:
        print(err, file=sys.stderr)
        return 2
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    if args.command == "receiver":
        return cmd_receiver(settings)
    if args.command == "manual":
        return cmd_manual(settings, args.server, args.did, args.why)
    store = _store(settings, f"cli-{args.command}")
    try:
        if args.command == "init":
            return asyncio.run(cmd_init(store))
        if args.command == "status":
            return asyncio.run(cmd_status(store))
        if args.command == "log":
            if args.ids:
                return asyncio.run(cmd_ids(store, args.limit))
            return asyncio.run(cmd_log(store, args.limit, args.status, args.all))
        if args.command == "freeze":
            return asyncio.run(cmd_freeze(store, args.action, args.reason))
        if args.command == "requeue":
            done = asyncio.run(requeue(store, args.event_id))
            print(
                f"Event #{args.event_id} "
                + ("queued again." if done else "isn't parked.")
            )
            return 0 if done else 1
        if args.command == "dispatcher":
            return asyncio.run(cmd_dispatcher(settings))
    except StoreError as err:
        print(f"Ops store: {err}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
