"""A small time-to-live cache that can fall back to stale data.

Lessons: "Dynamic Resource Discovery" (cache discovery results with a TTL) and
"Graceful Degradation" (when the upstream service is down, give a meaningful
answer instead of a connection error). Every value comes back with a
`Freshness` that says where it came from, so a tool's answer always tells the
caller how old its data is. Stale data is never passed off as live.

Callers that ask for the same missing value at the same time share one fetch
(item 16b): ten agents woken by one event must not ask GitHub ten times.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TypeVar

from ops.common.errors import OpsError

T = TypeVar("T")

_RANK = {"live": 0, "cache": 1, "stale": 2}


@dataclass(frozen=True)
class Freshness:
    source: str  # "live", "cache" or "stale"
    fetched_at: float
    note: str | None = None

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        data: dict[str, Any] = {
            "source": self.source,
            "as_of": datetime.fromtimestamp(self.fetched_at, timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "age_s": max(0, int(now - self.fetched_at)),
        }
        if self.note:
            data["note"] = self.note
        return data


def combine(items: Iterable[Freshness]) -> Freshness:
    """Freshness of an answer built from several lookups: the worst one wins."""
    items = list(items)
    if not items:
        return Freshness("live", time.time())
    worst = max(items, key=lambda f: (_RANK[f.source], -f.fetched_at))
    oldest = min(f.fetched_at for f in items)
    note = next((f.note for f in items if f.note), None)
    return Freshness(worst.source, oldest, note)


@dataclass
class _Entry:
    value: Any
    fetched_at: float


class TTLCache:
    """In-memory cache keyed by string, bounded in size (least recently used goes).

    `get` returns a fresh cached value, or fetches a new one. If the fetch
    fails with a degradable error (upstream down or rate limited) and an older
    value exists that is at most `max_stale_s` old, that value is returned,
    marked "stale". Any other error, or no usable value, is raised.
    """

    def __init__(
        self,
        *,
        max_entries: int = 1024,
        max_stale_s: float = 24 * 3600,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._max_entries = max_entries
        self._max_stale_s = max_stale_s
        self._clock = clock
        self._flights: dict[str, asyncio.Task[Any]] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def invalidate(self, key: str) -> None:
        """Forget a value that a write just made stale. A fetch that began
        before the write may still be running: its answer isn't kept either."""
        self._entries.pop(key, None)
        self._flights.pop(key, None)

    def put(self, key: str, value: Any) -> None:
        """Store a value fetched outside `get` (say, a fresh read before a write)."""
        self._flights.pop(key, None)  # an older fetch mustn't overwrite it
        self._store(key, value, self._clock())

    def _store(self, key: str, value: Any, at: float) -> None:
        self._entries[key] = _Entry(value, at)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    async def get(
        self,
        key: str,
        ttl_s: float | Callable[[Any], float],
        fetch: Callable[[], Awaitable[T]],
    ) -> tuple[T, Freshness]:
        """`ttl_s` may be a function of the cached value (say, short while a run is active)."""
        now = self._clock()
        entry = self._entries.get(key)
        ttl = ttl_s(entry.value) if callable(ttl_s) and entry is not None else ttl_s
        if entry is not None and now - entry.fetched_at < ttl:  # type: ignore[operator]
            self._entries.move_to_end(key)
            return entry.value, Freshness("cache", entry.fetched_at)
        flight = self._flights.get(key)
        if flight is None:
            flight = asyncio.create_task(self._fetch(key, fetch, now))
            self._flights[key] = flight
            flight.add_done_callback(lambda done: self._landed(key, done))
        try:
            # Shielded: a caller that gives up doesn't take the others' answer away.
            value, fetched_at = await asyncio.shield(flight)
        except OpsError as err:
            usable = entry is not None and now - entry.fetched_at <= self._max_stale_s
            if err.degradable and usable:
                age = int(now - entry.fetched_at)
                note = (
                    f"Upstream failed ({err.code.value}: {err.message}). "
                    f"Showing data from {age} s ago."
                )
                return entry.value, Freshness("stale", entry.fetched_at, note)
            raise
        return value, Freshness("live", fetched_at)

    async def _fetch(
        self, key: str, fetch: Callable[[], Awaitable[T]], started: float
    ) -> tuple[T, float]:
        value = await fetch()
        if self._flights.get(key) is asyncio.current_task():
            self._store(key, value, started)
        return value, started

    def _landed(self, key: str, flight: asyncio.Task[Any]) -> None:
        if self._flights.get(key) is flight:
            del self._flights[key]
        if not flight.cancelled():
            flight.exception()  # seen, even if every caller gave up
