"""A real PostgreSQL for the ops store tests (item 7).

The tests run only when LM_OPS_TEST_STORE_DB names a database they may wipe:

  LM_OPS_TEST_STORE_HOST      default 127.0.0.1
  LM_OPS_TEST_STORE_PORT      default 5432
  LM_OPS_TEST_STORE_DB        the scratch database (dropped and rebuilt per test)
  LM_OPS_TEST_STORE_USER      default lmops_ops
  LM_OPS_TEST_STORE_PASSWORD

CI's `ops` job starts a PostgreSQL service for them (.github/workflows/ci.yml).
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from ops.common.store import Store, StoreSettings

TEST_DB = os.environ.get("LM_OPS_TEST_STORE_DB")

needs_store = unittest.skipUnless(
    TEST_DB, "set LM_OPS_TEST_STORE_DB (a scratch database) to run the ops store tests"
)


class StoreTestCase(unittest.IsolatedAsyncioTestCase):
    """Each test gets an empty ops store at the latest schema."""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        password = Path(self._tmp.name) / "store.password"
        password.write_text(os.environ.get("LM_OPS_TEST_STORE_PASSWORD", "") + "\n")
        password.chmod(0o600)
        self.store_settings = StoreSettings(
            host=os.environ.get("LM_OPS_TEST_STORE_HOST", "127.0.0.1"),
            port=int(os.environ.get("LM_OPS_TEST_STORE_PORT", "5432")),
            dbname=TEST_DB or "",
            user=os.environ.get("LM_OPS_TEST_STORE_USER", "lmops_ops"),
            password_file=password,
        )
        self.store = Store(self.store_settings, application="lm-ops-tests")
        async with self.store.transaction() as cur:
            await cur.execute("DROP SCHEMA public CASCADE")
            await cur.execute("CREATE SCHEMA public")
        await self.store.init()

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()
