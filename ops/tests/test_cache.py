import unittest

from ops.common.cache import Freshness, TTLCache, combine
from ops.common.errors import ErrorCode, OpsError
from ops.tests.support import Clock


class Upstream:
    def __init__(self) -> None:
        self.calls = 0
        self.error: OpsError | None = None

    async def fetch(self) -> str:
        self.calls += 1
        if self.error:
            raise self.error
        return f"value {self.calls}"


class TTLCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.cache = TTLCache(clock=self.clock, max_stale_s=3600)
        self.upstream = Upstream()

    async def test_fresh_value_is_served_from_cache(self) -> None:
        value, fresh = await self.cache.get("k", 60, self.upstream.fetch)
        self.assertEqual((value, fresh.source), ("value 1", "live"))
        self.clock.now += 30
        value, fresh = await self.cache.get("k", 60, self.upstream.fetch)
        self.assertEqual(
            (value, fresh.source, self.upstream.calls), ("value 1", "cache", 1)
        )

    async def test_expired_value_is_fetched_again(self) -> None:
        await self.cache.get("k", 60, self.upstream.fetch)
        self.clock.now += 61
        value, fresh = await self.cache.get("k", 60, self.upstream.fetch)
        self.assertEqual((value, fresh.source), ("value 2", "live"))

    async def test_upstream_outage_serves_stale_value_with_a_note(self) -> None:
        await self.cache.get("k", 60, self.upstream.fetch)
        self.clock.now += 600
        self.upstream.error = OpsError(
            ErrorCode.UPSTREAM_UNAVAILABLE, "Can't reach GitHub."
        )
        value, fresh = await self.cache.get("k", 60, self.upstream.fetch)
        self.assertEqual((value, fresh.source), ("value 1", "stale"))
        self.assertIn("Showing data from 600 s ago", fresh.note or "")

    async def test_other_errors_are_never_hidden_by_stale_data(self) -> None:
        await self.cache.get("k", 60, self.upstream.fetch)
        self.clock.now += 600
        self.upstream.error = OpsError(
            ErrorCode.UPSTREAM_AUTH_FAILED, "Bad credential."
        )
        with self.assertRaises(OpsError):
            await self.cache.get("k", 60, self.upstream.fetch)

    async def test_too_old_data_is_not_served(self) -> None:
        await self.cache.get("k", 60, self.upstream.fetch)
        self.clock.now += 3601
        self.upstream.error = OpsError(
            ErrorCode.UPSTREAM_UNAVAILABLE, "Can't reach GitHub."
        )
        with self.assertRaises(OpsError):
            await self.cache.get("k", 60, self.upstream.fetch)

    async def test_ttl_can_depend_on_the_value(self) -> None:
        await self.cache.get(
            "k", lambda value: 5 if value == "value 1" else 60, self.upstream.fetch
        )
        self.clock.now += 6
        value, _ = await self.cache.get(
            "k", lambda value: 5 if value == "value 1" else 60, self.upstream.fetch
        )
        self.assertEqual(value, "value 2")

    async def test_size_is_bounded(self) -> None:
        cache = TTLCache(clock=self.clock, max_entries=2)
        for key in "abc":
            await cache.get(key, 60, self.upstream.fetch)
        self.assertEqual(len(cache), 2)


class CombineTests(unittest.TestCase):
    def test_worst_source_and_oldest_time_win(self) -> None:
        combined = combine(
            [
                Freshness("live", 100),
                Freshness("stale", 50, "GitHub down"),
                Freshness("cache", 80),
            ]
        )
        self.assertEqual(
            (combined.source, combined.fetched_at, combined.note),
            ("stale", 50, "GitHub down"),
        )

    def test_to_dict(self) -> None:
        info = Freshness("cache", 1_765_640_000).to_dict(now=1_765_640_042)
        self.assertEqual(
            info, {"source": "cache", "as_of": "2025-12-13T15:33:20Z", "age_s": 42}
        )


if __name__ == "__main__":
    unittest.main()
