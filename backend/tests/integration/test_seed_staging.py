"""The staging seed against PostgreSQL: every record goes through the services."""

from __future__ import annotations

import os
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

INTEGRATION_DATABASE_URL = os.getenv("LOAN_MANAGER_INTEGRATION_DATABASE_URL")
if not INTEGRATION_DATABASE_URL:
    raise unittest.SkipTest(
        "Set LOAN_MANAGER_INTEGRATION_DATABASE_URL to run PostgreSQL integration tests"
    )

os.environ["DATABASE_URL"] = INTEGRATION_DATABASE_URL
os.environ.setdefault("AUTH_SECRET_KEY", "integration-test-secret")

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app.core.security import hash_password  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.models.audit_log import AuditLog  # noqa: E402
from app.models.borrower import Borrower  # noqa: E402
from app.models.late_charge import LateCharge  # noqa: E402
from app.models.loan import Loan  # noqa: E402
from app.models.payment import Payment  # noqa: E402
from app.models.user import User  # noqa: E402
from scripts import seed_staging  # noqa: E402


class SeedStagingIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        backend_dir = Path(__file__).resolve().parents[2]
        command.upgrade(Config(str(backend_dir / "alembic.ini")), "head")

    @classmethod
    def tearDownClass(cls) -> None:
        engine.dispose()

    def test_seed_makes_every_kind_of_record_through_the_services(self) -> None:
        db = SessionLocal()
        try:
            user = User(
                full_name="Staging Smoke Test",
                email=f"smoke-{uuid4()}@staging.loan-manager.invalid",
                password_hash=hash_password("integration-smoke-pass"),
                role="admin",
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            audit_before = db.scalar(select(func.count()).select_from(AuditLog))

            summary = seed_staging.seed(db, user=user, today=date.today())

            self.assertEqual(
                (summary.borrowers, summary.loans, summary.payments), (8, 6, 4)
            )
            self.assertGreater(summary.overdue_items, 0)
            self.assertGreater(summary.late_charges, 0)

            borrowers = list(
                db.scalars(
                    select(Borrower).where(Borrower.notes == seed_staging.FAKE_NOTE)
                )
            )
            mine = [b for b in borrowers if b.created_at is not None]
            self.assertGreaterEqual(len(mine), 8)
            self.assertIn(None, {b.phone_number for b in mine})
            self.assertIn("inactive", {b.status for b in mine})

            loans = list(
                db.scalars(select(Loan).where(Loan.created_by_user_id == user.id))
            )
            self.assertEqual([loan.status for loan in loans].count("draft"), 1)
            self.assertTrue(
                all(isinstance(loan.principal_amount, Decimal) for loan in loans)
            )

            payments = list(
                db.scalars(
                    select(Payment).where(Payment.recorded_by_user_id == user.id)
                )
            )
            self.assertEqual(len(payments), 4)
            self.assertTrue(all(p.allocations for p in payments))
            late = db.scalar(
                select(func.count())
                .select_from(LateCharge)
                .join(Loan, LateCharge.loan_id == Loan.id)
                .where(Loan.created_by_user_id == user.id)
            )
            self.assertGreater(late, 0)

            # Every change went through the services, so each is audited.
            audit_after = db.scalar(select(func.count()).select_from(AuditLog))
            self.assertGreaterEqual(audit_after - audit_before, 8 + 6 + 4)
            self.assertTrue(seed_staging.has_data(db))
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
