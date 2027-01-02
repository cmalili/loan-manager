"""The ops store: a small PostgreSQL database shared by every ops process.

Design section 8. The event queue, the write counters behind the hourly
budgets, and the freeze switch live here, not in one process's memory, so the
servers, the webhook receiver and the dispatcher (and, from item 17, two
copies of a server) all see the same state.

It runs as a container under `lmops` (docs/ops/events.md) and listens on
127.0.0.1 only. Every process reaches it with the same settings:

  LM_OPS_STORE_HOST           default 127.0.0.1
  LM_OPS_STORE_PORT           default 15432
  LM_OPS_STORE_DB             default lmops_ops
  LM_OPS_STORE_USER           default lmops_ops
  LM_OPS_STORE_PASSWORD_FILE  default ~/.config/lm-ops/ops-store.password (mode 600)

The servers keep up to 4 connections open between operations (`keep`, item
16b): a new one costs about 7 ms with the password check, a kept one 0.3. If the
database restarted meanwhile, the first thing sent on a kept connection fails
and a new one takes its place. Short-lived commands open one per operation.
 A process that can't reach the store keeps reading but refuses
writes (fail closed, ops/common/guard.py).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from ops.common.settings import private_file_problem

DEFAULT_PASSWORD_FILE = "~/.config/lm-ops/ops-store.password"
SCHEMA_LOCK = 7_000_001  # advisory lock id: one schema change at a time
CONNECT_TIMEOUT_S = 3

# Schema changes, applied in order by `Store.init()` (python -m ops.events init).
# Never edit a shipped step: add a new one.
SCHEMA: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE events (
            id             bigserial PRIMARY KEY,
            type           text        NOT NULL,
            key            text        NOT NULL,
            priority       smallint    NOT NULL,
            source         text        NOT NULL,
            payload        jsonb       NOT NULL DEFAULT '{}'::jsonb,
            correlation_id text        NOT NULL,
            status         text        NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'running', 'done', 'skipped', 'parked')),
            attempts       smallint    NOT NULL DEFAULT 0,
            duplicates     integer     NOT NULL DEFAULT 0,
            received_at    timestamptz NOT NULL DEFAULT now(),
            available_at   timestamptz NOT NULL DEFAULT now(),
            started_at     timestamptz,
            finished_at    timestamptz,
            handler        text,
            outcome        text
        );
        CREATE INDEX events_ready ON events (priority, received_at) WHERE status = 'queued';
        CREATE INDEX events_key ON events (key, received_at DESC);
        CREATE INDEX events_received ON events (received_at DESC);

        CREATE TABLE writes (
            id             bigserial PRIMARY KEY,
            at             timestamptz NOT NULL DEFAULT now(),
            identity       text        NOT NULL,
            server         text        NOT NULL,
            tool           text        NOT NULL,
            correlation_id text
        );
        CREATE INDEX writes_at ON writes (at DESC);

        CREATE TABLE freeze_switch (
            id         smallint    PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            frozen     boolean     NOT NULL,
            reason     text        NOT NULL DEFAULT '',
            changed_by text        NOT NULL DEFAULT '',
            changed_at timestamptz NOT NULL DEFAULT now()
        );
        INSERT INTO freeze_switch (id, frozen, reason, changed_by) VALUES (1, false, 'initial', 'init');
        CREATE TABLE freeze_log (
            id         bigserial   PRIMARY KEY,
            frozen     boolean     NOT NULL,
            reason     text        NOT NULL,
            changed_by text        NOT NULL,
            changed_at timestamptz NOT NULL DEFAULT now()
        );

        CREATE TABLE cursors (
            name       text        PRIMARY KEY,
            value      jsonb       NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        );
        """,
    ),
    (
        2,
        """
        -- Item 8: approval requests (which GitHub run holds which approval) and
        -- their single use. GitHub stays the source of truth: every check reads
        -- the run and its reviews again.
        CREATE TABLE approval_requests (
            request_id     text        PRIMARY KEY,
            action         text        NOT NULL,
            target         text        NOT NULL,
            fingerprint    text        NOT NULL,
            run_id         bigint,
            url            text,
            requested_by   text        NOT NULL,
            correlation_id text,
            risk_score     integer,
            created_at     timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX approval_requests_subject
            ON approval_requests (action, target, fingerprint, created_at DESC);

        CREATE TABLE approval_uses (
            run_id         bigint      PRIMARY KEY,
            identity       text        NOT NULL,
            tool           text        NOT NULL,
            correlation_id text,
            used_at        timestamptz NOT NULL DEFAULT now()
        );
        """,
    ),
    (
        3,
        """
        -- Item 10: staging deployments, newest first. At most one runs at a
        -- time (the deploy lock: a second insert as 'running' fails), and the
        -- latest that succeeded is what staging should be running.
        CREATE TABLE deployments (
            id              bigserial   PRIMARY KEY,
            kind            text        NOT NULL,
            sha             text        NOT NULL,
            previous_sha    text,
            status          text        NOT NULL,
            requested_by    text        NOT NULL,
            correlation_id  text,
            approval_run_id bigint,
            steps           jsonb       NOT NULL DEFAULT '[]'::jsonb,
            error           text,
            created_at      timestamptz NOT NULL DEFAULT now(),
            finished_at     timestamptz
        );
        CREATE UNIQUE INDEX deployments_one_at_a_time
            ON deployments ((true)) WHERE status = 'running';
        CREATE INDEX deployments_recent ON deployments (created_at DESC);
        CREATE INDEX deployments_succeeded
            ON deployments (created_at DESC) WHERE status = 'succeeded';
        """,
    ),
    (
        4,
        """
        -- Item 12: notifications the monitoring server sent through ntfy. A
        -- notification whose key was sent within the de-dupe window isn't
        -- sent again, whichever server copy or agent asks (send_alert).
        CREATE TABLE notifications (
            id             bigserial   PRIMARY KEY,
            key            text        NOT NULL,
            kind           text        NOT NULL,
            severity       text        NOT NULL,
            title          text        NOT NULL,
            priority       smallint    NOT NULL,
            message_id     text,
            sent_by        text        NOT NULL,
            correlation_id text,
            sent_at        timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX notifications_key ON notifications (key, sent_at DESC);
        CREATE INDEX notifications_sent ON notifications (sent_at DESC);
        """,
    ),
    (
        5,
        """
        -- Item 13a: a restart is a deployment of kind 'restart', so it holds
        -- the same lock as deploys (D67). It names its service and the
        -- incident that allowed it; the server counts restarts per incident.
        ALTER TABLE deployments ADD COLUMN incident integer;
        ALTER TABLE deployments ADD COLUMN service text;
        CREATE INDEX deployments_incident ON deployments (incident)
            WHERE incident IS NOT NULL;
        """,
    ),
    (
        6,
        """
        -- Item 14a: the branches an agent created through the git server.
        -- Agents commit to and open pull requests from these only, and only
        -- the identity that created one may write to it (D78).
        CREATE TABLE git_branches (
            name        text        PRIMARY KEY,
            created_by  text        NOT NULL,
            base_sha    text        NOT NULL,
            created_at  timestamptz NOT NULL DEFAULT now()
        );
        """,
    ),
    (
        7,
        """
        -- Item 14b: a cleanup request keeps the branch names Christopher was
        -- shown, so the agent that asked deletes exactly those once he
        -- approves (D84). The fingerprint still covers each branch's commit.
        ALTER TABLE approval_requests ADD COLUMN branches text[];
        """,
    ),
    (
        8,
        """
        -- Item 15a: Terraform plans of the platform that the iac server saved.
        -- The plan itself is a file only that server reads; this row has its
        -- SHA-256 (what an approval is bound to, D88) and what Christopher is
        -- shown: addresses, actions and harmless values (D89). `content` is a
        -- hash of the changes alone, so two plans for the same changes match.
        -- An apply is a deployment of kind 'apply' (D90).
        CREATE TABLE platform_plans (
            id             bigserial   PRIMARY KEY,
            sha256         text        NOT NULL,
            content        text        NOT NULL,
            commit_sha     text        NOT NULL,
            details        jsonb       NOT NULL,
            requested_by   text        NOT NULL,
            correlation_id text,
            created_at     timestamptz NOT NULL DEFAULT now(),
            deployment_id  bigint
        );
        CREATE INDEX platform_plans_recent ON platform_plans (created_at DESC);
        """,
    ),
    (
        9,
        """
        -- Item 16b: one token bucket per identity and server, for the calls a
        -- minute in ops/policy.yaml. Unlogged: cheap to update on every call,
        -- and after a crash everyone simply starts with a full bucket.
        CREATE UNLOGGED TABLE rate_buckets (
            identity text             NOT NULL,
            server   text             NOT NULL,
            tokens   double precision NOT NULL,
            allowed  boolean          NOT NULL,
            at       timestamptz      NOT NULL,
            PRIMARY KEY (identity, server)
        );
        """,
    ),
]
LATEST = SCHEMA[-1][0]


class StoreError(Exception):
    """The store couldn't be reached or used."""


@dataclass(frozen=True)
class StoreSettings:
    host: str = "127.0.0.1"
    port: int = 15432
    dbname: str = "lmops_ops"
    user: str = "lmops_ops"
    password_file: Path = Path(DEFAULT_PASSWORD_FILE).expanduser()

    def describe(self) -> str:
        return f"{self.user}@{self.host}:{self.port}/{self.dbname}"


def store_settings(env: Mapping[str, str], problems: list[str]) -> StoreSettings:
    """The store's settings; problems (bad values) are added to `problems`.

    A missing password file is not a problem here: the process still starts,
    reads still work, and every write is refused until the store is set up.
    """
    host = env.get("LM_OPS_STORE_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1"):
        problems.append("LM_OPS_STORE_HOST: the ops store listens on this machine only")
    try:
        port = int(env.get("LM_OPS_STORE_PORT", "15432"))
        if not 1024 <= port <= 65535:
            raise ValueError
    except ValueError:
        problems.append("LM_OPS_STORE_PORT must be a number from 1024 to 65535")
        port = 15432
    return StoreSettings(
        host=host,
        port=port,
        dbname=env.get("LM_OPS_STORE_DB", "lmops_ops"),
        user=env.get("LM_OPS_STORE_USER", "lmops_ops"),
        password_file=Path(
            env.get("LM_OPS_STORE_PASSWORD_FILE", DEFAULT_PASSWORD_FILE)
        ).expanduser(),
    )


@dataclass(frozen=True)
class FreezeState:
    frozen: bool
    reason: str
    changed_by: str
    changed_at: datetime


class Store:
    def __init__(
        self,
        settings: StoreSettings,
        *,
        application: str = "lm-ops",
        keep: int = 0,
    ) -> None:
        """`keep`: connections to hold open between operations (long-running
        processes only; whoever sets it calls `aclose` when it's done)."""
        self.settings = settings
        self.application = application
        self.keep = keep
        self._idle: list[psycopg.AsyncConnection[Any]] = []
        self._loop: asyncio.AbstractEventLoop | None = None

    def setup_problem(self) -> str | None:
        """Why the store can't be used at all (no password file), or None."""
        if not self.settings.password_file.exists():
            return (
                f"no password file at {self.settings.password_file}: the ops store "
                "isn't set up (docs/ops/events.md)"
            )
        return private_file_problem(
            self.settings.password_file, "LM_OPS_STORE_PASSWORD_FILE"
        )

    def _password(self) -> str:
        problem = self.setup_problem()
        if problem:
            raise StoreError(problem)
        return self.settings.password_file.read_text(encoding="utf-8").strip()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[psycopg.AsyncCursor[Any]]:
        """One connection and one transaction; committed unless the block raises."""
        conn, transaction = await self._begin()
        try:
            try:
                async with conn.cursor() as cur:
                    yield cur
            except BaseException as err:
                await transaction.__aexit__(type(err), err, err.__traceback__)
                raise
            await transaction.__aexit__(None, None, None)
        except psycopg.Error as err:
            raise StoreError(f"ops store error: {type(err).__name__}: {err}") from err
        finally:
            await self._done_with(conn)

    async def _begin(self) -> tuple[psycopg.AsyncConnection[Any], Any]:
        """A connection with an open transaction. A kept connection whose BEGIN
        fails is gone (the database restarted); nothing ran on it, so another
        one is as good."""
        while (conn := self._kept()) is not None:
            transaction = conn.transaction()
            try:
                await transaction.__aenter__()
                return conn, transaction
            except psycopg.Error:
                await conn.close()
        conn = await self._connect()
        transaction = conn.transaction()
        try:
            await transaction.__aenter__()
        except psycopg.Error as err:
            await conn.close()
            raise StoreError(f"ops store error: {type(err).__name__}: {err}") from err
        return conn, transaction

    async def statement(self, query: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """One statement on its own, in a single round trip; returns its row.
        Only for a statement that may run twice: it's sent again if a kept
        connection turns out to be gone."""
        while True:
            conn = self._kept()
            fresh = conn is None
            if conn is None:
                conn = await self._connect()
            try:
                cur = await conn.execute(query, params)  # type: ignore[arg-type]
                row = await cur.fetchone()
                assert row is not None
                return row
            except psycopg.Error as err:
                if fresh or not conn.closed:
                    raise StoreError(
                        f"ops store error: {type(err).__name__}: {err}"
                    ) from err
            finally:
                await self._done_with(conn)

    async def _connect(self) -> psycopg.AsyncConnection[Any]:
        try:
            return await psycopg.AsyncConnection.connect(
                host=self.settings.host,
                port=self.settings.port,
                dbname=self.settings.dbname,
                user=self.settings.user,
                password=self._password(),
                connect_timeout=CONNECT_TIMEOUT_S,
                application_name=self.application[:60],
                row_factory=dict_row,
                autocommit=True,  # `transaction` opens each one explicitly
            )
        except psycopg.Error as err:
            raise StoreError(
                f"can't reach the ops store at {self.settings.describe()} "
                f"({type(err).__name__})"
            ) from err

    def _kept(self) -> psycopg.AsyncConnection[Any] | None:
        if self._loop is not asyncio.get_running_loop():
            self._idle, self._loop = [], asyncio.get_running_loop()
        return self._idle.pop() if self._idle else None

    async def _done_with(self, conn: psycopg.AsyncConnection[Any]) -> None:
        clean = (
            not conn.closed and conn.info.transaction_status is TransactionStatus.IDLE
        )
        if clean and len(self._idle) < self.keep:
            self._idle.append(conn)
        else:
            await conn.close()

    async def aclose(self) -> None:
        while self._idle:
            await self._idle.pop().close()

    # ---- schema ------------------------------------------------------------

    async def schema_version(self) -> int:
        async with self.transaction() as cur:
            await cur.execute("SELECT to_regclass('schema_version') AS t")
            row = await cur.fetchone()
            if not row or row["t"] is None:
                return 0
            await cur.execute(
                "SELECT coalesce(max(version), 0) AS v FROM schema_version"
            )
            row = await cur.fetchone()
            return int(row["v"]) if row else 0

    async def init(self) -> list[int]:
        """Apply the schema steps this database doesn't have yet; returns them."""
        applied = []
        async with self.transaction() as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
            await cur.execute(
                "CREATE TABLE IF NOT EXISTS schema_version ("
                " version integer PRIMARY KEY,"
                " applied_at timestamptz NOT NULL DEFAULT now())"
            )
            await cur.execute(
                "SELECT coalesce(max(version), 0) AS v FROM schema_version"
            )
            row = await cur.fetchone()
            current = int(row["v"]) if row else 0
            for version, sql in SCHEMA:
                if version > current:
                    await cur.execute(sql)  # type: ignore[arg-type]  # fixed SQL from this file
                    await cur.execute(
                        "INSERT INTO schema_version (version) VALUES (%s)", (version,)
                    )
                    applied.append(version)
        return applied

    async def require_schema(self) -> None:
        version = await self.schema_version()
        if version < LATEST:
            raise StoreError(
                f"the ops store has schema version {version}, this code needs {LATEST}: "
                "run `python -m ops.events init`"
            )

    # ---- freeze switch -----------------------------------------------------

    async def freeze_state(self) -> FreezeState:
        async with self.transaction() as cur:
            await cur.execute(
                "SELECT frozen, reason, changed_by, changed_at FROM freeze_switch WHERE id = 1"
            )
            row = await cur.fetchone()
        if row is None:
            raise StoreError(
                "the freeze switch is missing: run `python -m ops.events init`"
            )
        return FreezeState(**row)

    async def set_freeze(
        self, frozen: bool, reason: str, changed_by: str
    ) -> FreezeState:
        async with self.transaction() as cur:
            await cur.execute(
                "UPDATE freeze_switch SET frozen = %s, reason = %s, changed_by = %s,"
                " changed_at = now() WHERE id = 1"
                " RETURNING frozen, reason, changed_by, changed_at",
                (frozen, reason, changed_by),
            )
            row = await cur.fetchone()
            if row is None:
                raise StoreError(
                    "the freeze switch is missing: run `python -m ops.events init`"
                )
            await cur.execute(
                "INSERT INTO freeze_log (frozen, reason, changed_by) VALUES (%s, %s, %s)",
                (frozen, reason, changed_by),
            )
        return FreezeState(**row)

    async def freeze_history(self, limit: int = 10) -> list[dict[str, Any]]:
        async with self.transaction() as cur:
            await cur.execute(
                "SELECT frozen, reason, changed_by, changed_at FROM freeze_log"
                " ORDER BY id DESC LIMIT %s",
                (limit,),
            )
            return list(await cur.fetchall())

    # ---- housekeeping ------------------------------------------------------

    async def housekeeping(
        self,
        *,
        writes_days: int = 7,
        events_days: int = 90,
        notifications_days: int = 90,
    ) -> dict[str, int]:
        """Delete old write counters, finished events and old notification records."""
        async with self.transaction() as cur:
            await cur.execute(
                "DELETE FROM writes WHERE at < now() - make_interval(days => %s)",
                (writes_days,),
            )
            writes = cur.rowcount
            await cur.execute(
                "DELETE FROM events WHERE status IN ('done', 'skipped')"
                " AND received_at < now() - make_interval(days => %s)",
                (events_days,),
            )
            events = cur.rowcount
            notifications = 0
            # Until `python -m ops.events init` adds schema 4, there's no table.
            await cur.execute("SELECT to_regclass('notifications') AS t")
            row = await cur.fetchone()
            if row and row["t"] is not None:
                await cur.execute(
                    "DELETE FROM notifications WHERE sent_at < now() - make_interval(days => %s)",
                    (notifications_days,),
                )
                notifications = cur.rowcount
        return {
            "writes": max(writes, 0),
            "events": max(events, 0),
            "notifications": max(notifications, 0),
        }


async def status_line(store: Store) -> str:
    """One line for --check: whether writes can pass the guard, and the switch."""
    problem = store.setup_problem()
    if problem:
        return f"Ops store: NOT USABLE ({problem}). Reads work; every write will be refused."
    try:
        await store.require_schema()
        state = await store.freeze_state()
        async with store.transaction() as cur:
            await cur.execute(
                "SELECT count(*) AS n FROM writes WHERE at > now() - interval '1 hour'"
            )
            row = await cur.fetchone()
    except StoreError as err:
        return (
            f"Ops store: NOT USABLE ({err}). Reads work; every write will be refused."
        )
    switch = (
        f"FROZEN since {state.changed_at:%Y-%m-%d %H:%M} by {state.changed_by}: {state.reason}"
        if state.frozen
        else "writes allowed (freeze off)"
    )
    writes = row["n"] if row else 0
    return (
        f"Ops store: OK ({store.settings.describe()}, schema {LATEST}). {switch}; "
        f"{writes} write(s) in the last hour."
    )


def os_user() -> str:
    """Who ran a command, for the freeze log."""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return str(os.getuid())
