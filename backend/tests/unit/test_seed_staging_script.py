from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.models.user import User  # noqa: E402
from scripts import seed_staging  # noqa: E402


def admin(**overrides) -> User:
    values = dict(
        full_name="Staging Smoke Test",
        email="smoke@staging.loan-manager.invalid",
        password_hash="hashed",
        role="admin",
        is_active=True,
    )
    values.update(overrides)
    return User(**values)


class SeedStagingScriptTests(unittest.TestCase):
    def run_main(self, env: dict[str, str], db: MagicMock | None = None):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, env, clear=False),
            patch(
                "app.db.session.SessionLocal", return_value=db or MagicMock()
            ) as session,
            patch.object(seed_staging, "seed") as seed,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = seed_staging.main()
        return code, out.getvalue(), err.getvalue(), session, seed

    def test_refuses_outside_staging(self) -> None:
        for app_env in ("production", "development", ""):
            with self.subTest(app_env=app_env):
                code, _, err, session, seed = self.run_main(
                    {"APP_ENV": app_env, "SEED_USER_EMAIL": "smoke@x.invalid"}
                )
                self.assertEqual(code, 2)
                self.assertIn("APP_ENV=staging", err)
                session.assert_not_called()
                seed.assert_not_called()

    def test_needs_the_seed_user(self) -> None:
        code, _, err, _, seed = self.run_main(
            {"APP_ENV": "staging", "SEED_USER_EMAIL": ""}
        )
        self.assertEqual(code, 2)
        self.assertIn("SEED_USER_EMAIL", err)
        seed.assert_not_called()

    def test_the_seed_user_must_be_an_active_admin(self) -> None:
        for user in (None, admin(role="staff"), admin(is_active=False)):
            with self.subTest(user=user and (user.role, user.is_active)):
                db = MagicMock()
                db.scalar.return_value = user
                code, _, err, _, seed = self.run_main(
                    {"APP_ENV": "staging", "SEED_USER_EMAIL": "smoke@x.invalid"}, db
                )
                self.assertEqual(code, 2)
                self.assertIn("active admin", err)
                seed.assert_not_called()
                db.close.assert_called_once_with()

    def test_adds_nothing_when_borrowers_exist(self) -> None:
        db = MagicMock()
        db.scalar.side_effect = [admin(), 3]  # the user, then the borrower count
        code, out, _, _, seed = self.run_main(
            {"APP_ENV": "Staging", "SEED_USER_EMAIL": "smoke@x.invalid"}, db
        )
        self.assertEqual(code, 0)
        self.assertIn("nothing added", out)
        seed.assert_not_called()

    def test_seeds_an_empty_database(self) -> None:
        db = MagicMock()
        db.scalar.side_effect = [admin(), 0]
        code, _, _, _, seed = self.run_main(
            {"APP_ENV": "staging", "SEED_USER_EMAIL": "smoke@x.invalid"}, db
        )
        self.assertEqual(code, 0)
        seed.assert_called_once()
        self.assertEqual(
            seed.call_args.kwargs["user"].email, "smoke@staging.loan-manager.invalid"
        )

    def test_the_fake_borrowers_look_fake(self) -> None:
        names = [b.full_name for b in seed_staging.BORROWERS]
        self.assertTrue(all("(fake)" in name for name in names))
        phones = [b.phone_number for b in seed_staging.BORROWERS if b.phone_number]
        self.assertTrue(all(p.startswith("+1-555-01") for p in phones))
        self.assertIn(None, [b.phone_number for b in seed_staging.BORROWERS])


if __name__ == "__main__":
    unittest.main()
