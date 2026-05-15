from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.models.user import User  # noqa: E402
from scripts import create_admin  # noqa: E402


class CreateAdminScriptTests(unittest.TestCase):
    def test_main_creates_active_admin_user(self) -> None:
        db = MagicMock()
        db.scalar.return_value = None

        with (
            patch.object(create_admin, "SessionLocal", return_value=db),
            patch.object(
                create_admin,
                "parse_args",
                return_value=SimpleNamespace(
                    email="ADMIN@EXAMPLE.COM",
                    full_name="Local Admin",
                ),
            ),
            patch("builtins.print"),
            patch.dict(os.environ, {"ADMIN_PASSWORD": "secret-pass"}, clear=False),
        ):
            exit_code = create_admin.main()

        self.assertEqual(exit_code, 0)
        db.add.assert_called_once()
        created_user = db.add.call_args.args[0]
        self.assertIsInstance(created_user, User)
        self.assertEqual(created_user.email, "admin@example.com")
        self.assertEqual(created_user.full_name, "Local Admin")
        self.assertEqual(created_user.role, "admin")
        self.assertTrue(created_user.is_active)
        db.commit.assert_called_once_with()
        db.refresh.assert_called_once_with(created_user)
        db.close.assert_called_once_with()

    def test_main_is_idempotent_for_existing_active_admin(self) -> None:
        existing_user = User(
            full_name="Local Admin",
            email="admin@example.com",
            password_hash="hashed",
            role="admin",
            is_active=True,
        )
        db = MagicMock()
        db.scalar.return_value = existing_user

        with (
            patch.object(create_admin, "SessionLocal", return_value=db),
            patch.object(
                create_admin,
                "parse_args",
                return_value=SimpleNamespace(
                    email="admin@example.com",
                    full_name="Local Admin",
                ),
            ),
            patch("builtins.print"),
            patch.dict(os.environ, {"ADMIN_PASSWORD": "secret-pass"}, clear=False),
        ):
            exit_code = create_admin.main()

        self.assertEqual(exit_code, 0)
        db.add.assert_not_called()
        db.commit.assert_not_called()
        db.close.assert_called_once_with()

    def test_main_rejects_existing_non_admin_user(self) -> None:
        existing_user = User(
            full_name="Staff User",
            email="staff@example.com",
            password_hash="hashed",
            role="staff",
            is_active=True,
        )
        db = MagicMock()
        db.scalar.return_value = existing_user

        with (
            patch.object(create_admin, "SessionLocal", return_value=db),
            patch.object(
                create_admin,
                "parse_args",
                return_value=SimpleNamespace(
                    email="staff@example.com",
                    full_name="Staff User",
                ),
            ),
            patch.dict(os.environ, {"ADMIN_PASSWORD": "secret-pass"}, clear=False),
        ):
            with self.assertRaisesRegex(SystemExit, "not an active admin"):
                create_admin.main()

        db.add.assert_not_called()
        db.commit.assert_not_called()
        db.close.assert_called_once_with()

    def test_read_password_requires_env_when_not_interactive(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(sys.stdin, "isatty", return_value=False),
        ):
            with self.assertRaisesRegex(SystemExit, "ADMIN_PASSWORD is required"):
                create_admin.read_password()


if __name__ == "__main__":
    unittest.main()
