from __future__ import annotations

import os
import unittest
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from fastapi.testclient import TestClient  # noqa: E402
from prometheus_client import REGISTRY  # noqa: E402

from app.core import metrics  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.main import create_application  # noqa: E402


def count(method: str, route: str, status: str) -> float:
    value = REGISTRY.get_sample_value(
        "loan_manager_http_requests_total",
        {"method": method, "route": route, "status": status},
    )
    return value or 0.0


def timed(method: str, route: str) -> float:
    value = REGISTRY.get_sample_value(
        "loan_manager_http_request_duration_seconds_count",
        {"method": method, "route": route},
    )
    return value or 0.0


class RequestMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(create_application())

    def test_requests_are_counted_by_route_template_not_raw_path(self) -> None:
        borrower = "/api/v1/borrowers/{borrower_id}"
        before = (
            count("GET", "/health", "200"),
            count("GET", borrower, "401"),
            timed("GET", borrower),
        )

        self.assertEqual(self.client.get("/health").status_code, 200)
        # No token: refused before any database access, but the route matched.
        borrower_id = str(uuid4())
        response = self.client.get(f"/api/v1/borrowers/{borrower_id}")
        self.assertEqual(response.status_code, 401)

        self.assertEqual(count("GET", "/health", "200"), before[0] + 1)
        self.assertEqual(count("GET", borrower, "401"), before[1] + 1)
        self.assertEqual(timed("GET", borrower), before[2] + 1)
        labels = [
            value
            for family in REGISTRY.collect()
            if family.name.startswith("loan_manager_http")
            for sample in family.samples
            for value in sample.labels.values()
        ]
        self.assertNotIn(borrower_id, " ".join(labels))

    def test_paths_that_match_no_route_share_one_label(self) -> None:
        before = count("GET", metrics.UNMATCHED, "404")
        for path in ("/wp-login.php", "/.env", f"/{uuid4()}"):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(count("GET", metrics.UNMATCHED, "404"), before + 3)

    def test_an_unhandled_error_counts_as_a_500(self) -> None:
        app = create_application()

        @app.get("/boom")
        def boom() -> None:
            raise RuntimeError("bug")

        before = count("GET", "/boom", "500")
        response = TestClient(app, raise_server_exceptions=False).get("/boom")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(count("GET", "/boom", "500"), before + 1)

    def test_unknown_methods_are_grouped(self) -> None:
        before = count("other", metrics.UNMATCHED, "404")
        self.client.request("PROPFIND", "/nothing")
        self.assertEqual(count("other", metrics.UNMATCHED, "404"), before + 1)


class MetricsEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        metrics._served_on = None

    def tearDown(self) -> None:
        metrics._served_on = None

    def test_served_once_and_only_with_a_port(self) -> None:
        with patch("app.core.metrics.start_http_server") as start:
            metrics.serve_metrics(None, "127.0.0.1")
            start.assert_not_called()
            metrics.serve_metrics(9100, "127.0.0.1")
            metrics.serve_metrics(9100, "127.0.0.1")
        start.assert_called_once_with(9100, addr="127.0.0.1")

    def test_the_app_starts_it_from_settings(self) -> None:
        with (
            patch("app.main.settings") as settings,
            patch("app.core.metrics.start_http_server") as start,
        ):
            settings.cors_allowed_origins = ()
            settings.metrics_port = 9123
            settings.metrics_addr = "10.0.0.5"
            with TestClient(create_application()):
                pass
        start.assert_called_once_with(9123, addr="10.0.0.5")


class MetricsPortSettingTests(unittest.TestCase):
    def test_off_unless_set(self) -> None:
        for value in (None, "", "  "):
            env = {} if value is None else {"METRICS_PORT": value}
            with patch.dict(os.environ, env, clear=True):
                self.assertIsNone(get_settings().metrics_port)
                self.assertEqual(get_settings().metrics_addr, "127.0.0.1")

    def test_the_address_is_an_ip(self) -> None:
        with patch.dict(os.environ, {"METRICS_ADDR": " ::1 "}, clear=True):
            self.assertEqual(get_settings().metrics_addr, "::1")
        with patch.dict(os.environ, {"METRICS_ADDR": "everywhere"}, clear=True):
            with self.assertRaises(RuntimeError):
                get_settings()

    def test_a_port_from_1024(self) -> None:
        with patch.dict(os.environ, {"METRICS_PORT": "9100"}, clear=True):
            self.assertEqual(get_settings().metrics_port, 9100)
        for bad in ("80", "70000", "nine"):
            with patch.dict(os.environ, {"METRICS_PORT": bad}, clear=True):
                with self.assertRaises(RuntimeError):
                    get_settings()


if __name__ == "__main__":
    unittest.main()
