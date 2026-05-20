from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from app.core.config import DEVELOPMENT_AUTH_SECRET, get_settings


class ConfigTests(unittest.TestCase):
    def test_get_settings_uses_development_defaults(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            settings = get_settings()

        self.assertEqual(settings.app_env, "development")
        self.assertFalse(settings.is_production)
        self.assertEqual(settings.auth_secret_key, DEVELOPMENT_AUTH_SECRET)
        self.assertEqual(
            settings.cors_allowed_origins,
            ("http://localhost:3000", "http://127.0.0.1:3000"),
        )

    def test_get_settings_requires_auth_secret_in_production(self) -> None:
        with patch.dict(
            os.environ,
            {
                "APP_ENV": "production",
                "CORS_ALLOWED_ORIGINS": "https://loan-manager.example.internal",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "AUTH_SECRET_KEY is required",
            ):
                get_settings()

    def test_get_settings_rejects_placeholder_auth_secret_in_production(self) -> None:
        with patch.dict(
            os.environ,
            {
                "APP_ENV": "production",
                "AUTH_SECRET_KEY": "local-dev-secret-change-me",
                "CORS_ALLOWED_ORIGINS": "https://loan-manager.example.internal",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "development placeholder"):
                get_settings()

    def test_get_settings_rejects_short_auth_secret_in_production(self) -> None:
        with patch.dict(
            os.environ,
            {
                "APP_ENV": "production",
                "AUTH_SECRET_KEY": "too-short",
                "CORS_ALLOWED_ORIGINS": "https://loan-manager.example.internal",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "at least 32 characters"):
                get_settings()

    def test_get_settings_rejects_insecure_cors_origin_in_production(self) -> None:
        with patch.dict(
            os.environ,
            {
                "APP_ENV": "production",
                "AUTH_SECRET_KEY": "x" * 32,
                "CORS_ALLOWED_ORIGINS": "http://loan-manager.example.internal",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTPS non-local origins"):
                get_settings()

    def test_get_settings_accepts_production_values(self) -> None:
        with patch.dict(
            os.environ,
            {
                "APP_ENV": "production",
                "AUTH_SECRET_KEY": "x" * 32,
                "ACCESS_TOKEN_EXPIRE_MINUTES": "45",
                "CORS_ALLOWED_ORIGINS": (
                    "https://loan-manager.example.internal,"
                    "https://loan-manager-admin.example.internal"
                ),
            },
            clear=True,
        ):
            settings = get_settings()

        self.assertEqual(settings.app_env, "production")
        self.assertTrue(settings.is_production)
        self.assertEqual(settings.auth_secret_key, "x" * 32)
        self.assertEqual(settings.access_token_expire_minutes, 45)
        self.assertEqual(
            settings.cors_allowed_origins,
            (
                "https://loan-manager.example.internal",
                "https://loan-manager-admin.example.internal",
            ),
        )


if __name__ == "__main__":
    unittest.main()
