from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.main import app  # noqa: E402


class MainRouteTests(unittest.TestCase):
    def _endpoint_for_path(self, path: str):
        for route in app.routes:
            if getattr(route, "path", None) == path:
                return route.endpoint
        self.fail(f"Route {path} was not registered")

    def test_health_check_returns_ok(self) -> None:
        health_check = self._endpoint_for_path("/health")

        self.assertEqual(health_check(), {"status": "ok"})

    def test_readiness_check_returns_ready_when_database_connects(self) -> None:
        readiness_check = self._endpoint_for_path("/ready")

        self.assertEqual(readiness_check(), {"status": "ready"})

    def test_readiness_check_returns_503_when_database_is_unavailable(self) -> None:
        readiness_check = self._endpoint_for_path("/ready")

        with patch(
            "app.main.engine.connect",
            side_effect=SQLAlchemyError("database unavailable"),
        ):
            with self.assertRaises(HTTPException) as exc_info:
                readiness_check()

        self.assertEqual(exc_info.exception.status_code, 503)
        self.assertEqual(exc_info.exception.detail, "Database is not ready")


if __name__ == "__main__":
    unittest.main()
