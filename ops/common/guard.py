"""Two checks before every write, on every server (item 7, design 5.3).

1. The freeze switch. While it's on, every write is refused (FROZEN), for
   every identity, whatever the policy grants. One command turns it on or off
   (python -m ops.events freeze).
2. The hourly write budgets from ops/policy.yaml: the caller's role limit and
   the cap for all identities together. A write that fits is counted before it
   runs; one that doesn't is refused (BUDGET_EXHAUSTED) with the time until
   the oldest counted write leaves the hour.

Both live in the ops store, so every server, and every copy of a server, sees
the same switch and the same counts. If the store can't be reached, writes are
refused (fail closed) and reads go on.

Lesson: Security and Access Control in MCP (contextual authorization, rate
limiting) and design fix 8 (budgets and a freeze switch against runaway loops).
"""

from __future__ import annotations

from collections.abc import Callable

from ops.common import errors
from ops.common.errors import ErrorCode, OpsError
from ops.common.policy import Policy
from ops.common.ratelimit import RateLimiter
from ops.common.store import Store, StoreError

BUDGET_LOCK = 7_000_002  # advisory lock id: budget checks one at a time
WINDOW = "1 hour"

_COUNT = """
SELECT count(*) FILTER (WHERE identity = %(who)s) AS mine,
       count(*) AS everyone,
       ceil(extract(epoch FROM min(at) FILTER (WHERE identity = %(who)s)
            + interval '1 hour' - now())) AS mine_retry,
       ceil(extract(epoch FROM min(at) + interval '1 hour' - now())) AS all_retry
FROM writes
WHERE at > now() - interval '1 hour'
"""


def _not_set_up(problem: str) -> OpsError:
    return OpsError(
        ErrorCode.UPSTREAM_UNAVAILABLE,
        f"Writes are refused because the ops store can't be used: {problem}.",
        remediation=(
            "An operator must set up or start the ops store (docs/ops/events.md). "
            "Reads still work."
        ),
        retry_safe=False,
    )


class WriteGuard:
    def __init__(
        self,
        store: Store | None,
        server: str,
        policy: Callable[[], Policy],
        *,
        limiter: RateLimiter | None = None,
    ) -> None:
        """`limiter`: how often anyone may call at all, reads included (item
        16b); the access middleware asks it first."""
        self.limiter = limiter
        self.store = store
        self.server = server
        self._policy = policy

    def problem(self) -> str | None:
        if self.store is None:
            return "no ops store configured"
        return self.store.setup_problem()

    async def freeze_off(self) -> bool:
        """The policy condition `freeze_off`: true only if the store says so."""
        if self.problem() or self.store is None:
            return False
        try:
            return not (await self.store.freeze_state()).frozen
        except StoreError:
            return False  # can't tell: not off

    async def check(self, identity: str | None, tool: str) -> OpsError | None:
        """None if the write may run (and it is now counted), else the refusal."""
        problem = self.problem()
        if problem or self.store is None:
            return _not_set_up(problem or "no ops store configured")
        policy = self._policy()
        limit = policy.writes_per_hour(identity)
        cap = policy.all_writes_per_hour
        role = policy.role_of(identity)
        try:
            async with self.store.transaction() as cur:
                await cur.execute(
                    "SELECT frozen, reason, changed_by, changed_at FROM freeze_switch WHERE id = 1"
                )
                freeze = await cur.fetchone()
                if freeze is None:
                    return _not_set_up(
                        "the freeze switch is missing (run `python -m ops.events init`)"
                    )
                if freeze["frozen"]:
                    since = freeze["changed_at"].isoformat(timespec="seconds")
                    return OpsError(
                        ErrorCode.FROZEN,
                        f"Writes are frozen (since {since}, by {freeze['changed_by']}: "
                        f"{freeze['reason'] or 'no reason given'}). {tool} was not run.",
                        context={"frozen_by": freeze["changed_by"], "since": since},
                    )
                if limit <= 0:
                    return OpsError(
                        ErrorCode.BUDGET_EXHAUSTED,
                        f"{identity or 'This caller'} (role {role or 'none'}) has no write "
                        f"budget, so {tool} was not run.",
                        remediation=(
                            "Give the role `limits: {writes_per_hour: N}` in ops/policy.yaml "
                            "(reviewed in a pull request) if it should write."
                        ),
                        retry_safe=False,
                    )
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (BUDGET_LOCK,))
                await cur.execute(_COUNT, {"who": identity})
                counts = await cur.fetchone()
                assert counts is not None
                if counts["mine"] >= limit:
                    wait = max(int(counts["mine_retry"] or 0), 1)
                    return OpsError(
                        ErrorCode.BUDGET_EXHAUSTED,
                        f"{identity} has used its {limit} writes for the last hour "
                        f"(role {role}), so {tool} was not run.",
                        remediation=(
                            f"The next write fits in about {wait // 60 + 1} min. Don't loop: "
                            "report it. Budgets are `limits` in ops/policy.yaml."
                        ),
                        retry_safe=False,
                        retry_after_s=wait,
                        context={"writes_per_hour": limit, "scope": "identity"},
                    )
                if counts["everyone"] >= cap:
                    wait = max(int(counts["all_retry"] or 0), 1)
                    return OpsError(
                        ErrorCode.BUDGET_EXHAUSTED,
                        f"All identities together have used the {cap} writes allowed in "
                        f"the last hour, so {tool} was not run.",
                        remediation=(
                            f"The next write fits in about {wait // 60 + 1} min. A loop "
                            "somewhere may be writing; check the audit logs."
                        ),
                        retry_safe=False,
                        retry_after_s=wait,
                        context={"writes_per_hour": cap, "scope": "all"},
                    )
                await cur.execute(
                    "INSERT INTO writes (identity, server, tool, correlation_id)"
                    " VALUES (%s, %s, %s, %s)",
                    (
                        identity or "unknown",
                        self.server,
                        tool,
                        errors.correlation_id.get(),
                    ),
                )
        except StoreError as err:
            return _not_set_up(str(err))
        return None
