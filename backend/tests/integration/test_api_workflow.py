from __future__ import annotations

import os
import unittest
from datetime import date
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
from fastapi.testclient import TestClient  # noqa: E402

from app.core.security import hash_password  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models.user import User  # noqa: E402


class ApiWorkflowIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        backend_dir = Path(__file__).resolve().parents[2]
        alembic_cfg = Config(str(backend_dir / "alembic.ini"))
        command.upgrade(alembic_cfg, "head")

    @classmethod
    def tearDownClass(cls) -> None:
        engine.dispose()

    def setUp(self) -> None:
        self.client = TestClient(app)
        self.admin_email = f"admin-{uuid4()}@example.com"
        self.admin_password = "integration-secret-pass"

        db = SessionLocal()
        try:
            user = User(
                full_name="Integration Admin",
                email=self.admin_email,
                password_hash=hash_password(self.admin_password),
                role="admin",
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            self.admin_id = str(user.id)
        finally:
            db.close()

        response = self.client.post(
            "/api/v1/auth/login",
            json={"email": self.admin_email, "password": self.admin_password},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.token = response.json()["access_token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self) -> None:
        self.client.close()

    def test_staff_workflow_from_borrower_to_reporting(self) -> None:
        borrower_response = self.client.post(
            "/api/v1/borrowers/",
            headers=self.headers,
            json={
                "full_name": "Integration Borrower",
                "phone_number": "555-0199",
                "external_id_number": f"INT-{uuid4()}",
                "address": "100 Test Ave",
                "notes": "Created by integration test",
                "status": "active",
            },
        )
        self.assertEqual(borrower_response.status_code, 201, borrower_response.text)
        borrower = borrower_response.json()

        update_response = self.client.patch(
            f"/api/v1/borrowers/{borrower['id']}",
            headers=self.headers,
            json={"phone_number": "555-0200"},
        )
        self.assertEqual(update_response.status_code, 200, update_response.text)
        self.assertEqual(update_response.json()["phone_number"], "555-0200")

        loan_response = self.client.post(
            "/api/v1/loans/",
            headers=self.headers,
            json={
                "borrower_id": borrower["id"],
                "created_by_user_id": self.admin_id,
                "principal_amount": "1000.00",
                "repayment_frequency": "weekly",
                "term_length": 4,
                "start_date": date.today().isoformat(),
                "status": "active",
                "grace_period_days": 7,
                "notes": "Integration test loan",
            },
        )
        self.assertEqual(loan_response.status_code, 201, loan_response.text)
        loan = loan_response.json()

        schedule_response = self.client.get(
            f"/api/v1/loans/{loan['id']}/schedule",
            headers=self.headers,
        )
        self.assertEqual(schedule_response.status_code, 200, schedule_response.text)
        schedule = schedule_response.json()
        self.assertEqual(len(schedule), 4)
        self.assertEqual(schedule[0]["installment_number"], 1)

        payment_response = self.client.post(
            "/api/v1/payments/",
            headers=self.headers,
            json={
                "loan_id": loan["id"],
                "borrower_id": borrower["id"],
                "recorded_by_user_id": self.admin_id,
                "amount": "10.00",
                "payment_date": date.today().isoformat(),
                "payment_method": "Cash",
                "reference_code": f"INT-{uuid4()}",
                "notes": "Integration test payment",
            },
        )
        self.assertEqual(payment_response.status_code, 201, payment_response.text)
        payment = payment_response.json()
        self.assertEqual(payment["status"], "recorded")
        self.assertGreater(len(payment["allocations"]), 0)

        dashboard_response = self.client.get(
            f"/api/v1/reports/dashboard-summary?as_of_date={date.today().isoformat()}",
            headers=self.headers,
        )
        self.assertEqual(dashboard_response.status_code, 200, dashboard_response.text)
        self.assertIn("total_outstanding_balance", dashboard_response.json())


if __name__ == "__main__":
    unittest.main()
