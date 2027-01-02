"""How often one identity may call one server (item 16b).

Lesson: Performance Optimization and Monitoring (rate limiting that protects
the servers, and GitHub behind them, from an agent that loops).

A token bucket per identity and server. It holds one minute's worth of calls
(`calls_per_minute` in ops/policy.yaml, 60 by default) and fills up evenly, so
a job may start with a burst, but a loop is slowed to the average rate. A call
that finds the bucket empty is refused with RATE_LIMITED and the seconds to
wait; it never runs, and it doesn't make the wait longer.

The buckets live in the ops store, so two copies of a server (item 17) share
them. Unlike the write budgets, this check never stops the work when the store
is gone: it goes on with buckets in this process's memory and tries the store
again after half a minute. Reads must keep working without the store.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable

from ops.common.errors import ErrorCode, OpsError
from ops.common.policy import Policy
from ops.common.store import Store, StoreError

logger = logging.getLogger(__name__)

STORE_PAUSE_S = 30.0

# One statement, so two calls at the same moment can't both take the last token.
_TAKE = """
INSERT INTO rate_buckets AS b (identity, server, tokens, allowed, at)
VALUES (%(who)s, %(server)s, %(size)s - 1, true, clock_timestamp())
ON CONFLICT (identity, server) DO UPDATE SET
    (tokens, allowed, at) = (
        SELECT CASE WHEN now_has >= 1 THEN now_has - 1 ELSE now_has END,
               now_has >= 1,
               clock_timestamp()
        FROM (SELECT least(%(size)s, b.tokens + greatest(0,
                  extract(epoch FROM clock_timestamp() - b.at)::float8)
                  * %(per_s)s) AS now_has) AS filled
    )
RETURNING tokens, allowed
"""


class RateLimiter:
    def __init__(
        self,
        store: Store | None,
        server: str,
        policy: Callable[[], Policy],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.server = server
        self._policy = policy
        self._clock = clock
        self._store_after = 0.0
        self._memory: dict[str, tuple[float, float]] = {}  # tokens, at

    async def check(self, identity: str | None, what: str) -> OpsError | None:
        """None if the call may go ahead (and is now counted), else the refusal."""
        who = identity or "unknown"
        size = self._policy().calls_per_minute(identity)
        tokens, allowed = await self._take(who, size)
        if allowed:
            return None
        wait = max(1, math.ceil((1 - tokens) * 60 / size))
        return OpsError(
            ErrorCode.RATE_LIMITED,
            f"{who} has made its {size} calls a minute on {self.server}, so {what} "
            "was not run.",
            retry_after_s=wait,
            context={"calls_per_minute": size},
        )

    async def _take(self, who: str, size: int) -> tuple[float, bool]:
        if (
            self.store is not None
            and self._clock() >= self._store_after
            and self.store.setup_problem() is None
        ):
            try:
                row = await self.store.statement(
                    _TAKE,
                    {
                        "who": who,
                        "server": self.server,
                        "size": float(size),
                        "per_s": size / 60,
                    },
                )
                return float(row["tokens"]), bool(row["allowed"])
            except StoreError as err:
                # Also an older schema: `python -m ops.events init` adds the table.
                self._store_after = self._clock() + STORE_PAUSE_S
                logger.warning("Call limits are kept in memory for now (%s)", err)
        now = self._clock()
        tokens, at = self._memory.get(who, (float(size), now))
        tokens = min(float(size), tokens + (now - at) * size / 60)
        allowed = tokens >= 1
        self._memory[who] = (tokens - 1 if allowed else tokens, now)
        return self._memory[who][0], allowed
