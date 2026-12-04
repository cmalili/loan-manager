"""Real PostgreSQL API/transaction coverage for financial corrections."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import test_api_workflow as workflow
from alembic import command
from alembic.config import Config

from sqlalchemy import select

from app.core.security import hash_password
from app.db.session import SessionLocal
from app.models.audit_log import AuditLog
from app.models.late_charge import LateCharge
from app.models.loan import Loan
from app.models.payment import Payment
from app.models.payment_reversal import PaymentReversal
from app.models.repayment_schedule_item import RepaymentScheduleItem
from app.models.user import User
from app.services.overdue import process_loan_overdue_state
from app.services.payment import (
    total_outstanding_balance,
    list_schedule_items_for_loan,
    list_late_charges_for_loan,
)


class PaymentReversalIntegrationTests(workflow.ApiWorkflowIntegrationTests):
    def test_migration_downgrade_preserves_populated_reversal_history(self):
        loan = self.loan()
        payment = self.pay(loan)
        self.assertEqual(self.reverse(payment).status_code, 200)
        config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        with self.assertRaisesRegex(RuntimeError, "history must be preserved"):
            command.downgrade(config, "2960f8f6d267")
        with SessionLocal() as db:
            self.assertIsNotNone(
                db.scalar(
                    select(PaymentReversal).where(
                        PaymentReversal.payment_id == UUID(payment["id"])
                    )
                )
            )

    def test_correction_can_close_new_loan_and_reopen_original_for_same_borrower(self):
        original = self.loan()
        payment = self.pay(original, "130.00")
        newer = self.loan(borrower_id=original["borrower_id"])
        response = self.reverse(payment, replacement=self.replacement(newer, "130.00"))
        self.assertEqual(response.status_code, 200, response.text)
        with SessionLocal() as db:
            self.assertEqual(db.get(Loan, UUID(original["id"])).status, "active")
            self.assertEqual(db.get(Loan, UUID(newer["id"])).status, "closed")

    def test_future_dated_replacement_rolls_back(self):
        loan = self.loan()
        payment = self.pay(loan)
        replacement = self.replacement(loan)
        replacement["payment_date"] = (date.today() + timedelta(days=1)).isoformat()
        self.assertEqual(
            self.reverse(payment, replacement=replacement).status_code, 400
        )
        with SessionLocal() as db:
            self.assertEqual(db.get(Payment, UUID(payment["id"])).status, "recorded")

    def test_payment_context_exposes_validation_date(self):
        result = self.client.get("/api/v1/payments/context", headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["business_date"], date.today().isoformat())

    def test_historical_full_correction_does_not_create_transient_late_charge(self):
        start = date.today() - timedelta(days=80)
        loan = self.loan(start_date=start)
        payment = self.pay(loan, "130.00", payment_date=start + timedelta(days=1))
        request = self.replacement(loan, "130.00")
        request["payment_date"] = payment["payment_date"]
        response = self.reverse(payment, replacement=request)
        self.assertEqual(response.status_code, 200, response.text)
        with SessionLocal() as db:
            self.assertEqual(db.get(Loan, UUID(loan["id"])).status, "closed")
            self.assertIsNone(
                db.scalar(
                    select(LateCharge).where(LateCharge.loan_id == UUID(loan["id"]))
                )
            )

    def test_restored_late_principal_does_not_accrue_for_periods_it_was_paid(self):
        loan = self.loan(start_date=date.today() - timedelta(days=100))
        paid_on = date.today() - timedelta(days=30)
        with SessionLocal() as db:
            original = db.get(Loan, UUID(loan["id"]))
            process_loan_overdue_state(
                db, original, as_of_date=paid_on, created_by_user_id=UUID(self.admin_id)
            )
            db.flush()
            amount = total_outstanding_balance(
                list_schedule_items_for_loan(db, original.id),
                list_late_charges_for_loan(db, original.id),
            )
            charge = db.scalar(
                select(LateCharge).where(LateCharge.loan_id == original.id)
            )
            accrued = charge.accrued_interest_amount
            db.commit()
        payment = self.pay(loan, str(amount), payment_date=paid_on)
        response = self.reverse(payment)
        self.assertEqual(response.status_code, 200, response.text)
        with SessionLocal() as db:
            charge = db.scalar(
                select(LateCharge).where(LateCharge.loan_id == UUID(loan["id"]))
            )
            self.assertEqual(charge.accrued_interest_amount, accrued)
            self.assertEqual(charge.principal_paid, Decimal("0"))

    def test_reopening_old_paid_installment_applies_normal_late_charge_once(self):
        start = date.today() - timedelta(days=80)
        loan = self.loan(start_date=start)
        payment = self.pay(loan, "130.00", payment_date=start + timedelta(days=1))
        response = self.reverse(payment)
        self.assertEqual(response.status_code, 200, response.text)
        with SessionLocal() as db:
            charges = db.scalars(
                select(LateCharge).where(LateCharge.loan_id == UUID(loan["id"]))
            ).all()
            self.assertEqual(len(charges), 1)
            self.assertEqual(charges[0].charge_principal_amount, Decimal("13"))
            self.assertEqual(db.get(Loan, UUID(loan["id"])).status, "overdue")

    def loan(self, *, borrower_id=None, start_date=None):
        if borrower_id is None:
            response = self.client.post(
                "/api/v1/borrowers/",
                headers=self.headers,
                json={"full_name": "Reversal borrower", "phone_number": "555-1234"},
            )
            self.assertEqual(response.status_code, 201, response.text)
            borrower_id = response.json()["id"]
        response = self.client.post(
            "/api/v1/loans/",
            headers=self.headers,
            json={
                "borrower_id": borrower_id,
                "created_by_user_id": self.admin_id,
                "principal_amount": "100.00",
                "repayment_frequency": "monthly",
                "term_length": 1,
                "start_date": (start_date or date.today()).isoformat(),
                "status": "active",
                "grace_period_days": 7,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def pay(self, loan, amount="50.00", payment_date=None):
        response = self.client.post(
            "/api/v1/payments/",
            headers=self.headers,
            json={
                "loan_id": loan["id"],
                "borrower_id": loan["borrower_id"],
                "recorded_by_user_id": self.admin_id,
                "amount": amount,
                "payment_date": (payment_date or date.today()).isoformat(),
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def reverse(self, payment, *, replacement=None, headers=None):
        payload = {"reason": "Entered against the wrong payment"}
        if replacement is not None:
            payload["replacement"] = replacement
        return self.client.post(
            f"/api/v1/payments/{payment['id']}/reverse",
            headers=headers or self.headers,
            json=payload,
        )

    def replacement(self, loan, amount="20.00"):
        return {
            "loan_id": loan["id"],
            "borrower_id": loan["borrower_id"],
            "amount": amount,
            "payment_date": date.today().isoformat(),
        }

    def schedule(self, loan):
        response = self.client.get(
            f"/api/v1/loans/{loan['id']}/schedule", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        return response.json()[0]

    def test_reversal_preserves_allocations_and_records_actor_reason(self):
        loan = self.loan()
        payment = self.pay(loan)
        response = self.reverse(payment)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "reversed")
        self.assertEqual(result["allocations"], payment["allocations"])
        self.assertEqual(result["reversal"]["reversed_by_user_id"], self.admin_id)
        self.assertEqual(result["reversal"]["effective_date"], date.today().isoformat())
        item = self.schedule(loan)
        self.assertEqual(Decimal(item["principal_paid"]), Decimal("0"))
        self.assertEqual(Decimal(item["interest_paid"]), Decimal("0"))
        with SessionLocal() as db:
            logs = db.scalars(
                select(AuditLog).where(AuditLog.entity_id == UUID(payment["id"]))
            ).all()
            self.assertEqual({log.action_type for log in logs}, {"create", "reverse"})

    def test_later_payment_and_allocations_remain_unchanged(self):
        loan = self.loan()
        first = self.pay(loan, "10.00")
        later = self.pay(loan, "30.00")
        self.assertEqual(self.reverse(first).status_code, 200)
        result = self.client.get(
            f"/api/v1/payments/{later['id']}", headers=self.headers
        ).json()
        self.assertEqual(result, later)
        item = self.schedule(loan)
        self.assertEqual(Decimal(item["interest_paid"]), Decimal("20"))
        self.assertEqual(Decimal(item["principal_paid"]), Decimal("10"))

    def test_correction_is_linked_and_allocated(self):
        loan = self.loan()
        payment = self.pay(loan)
        response = self.reverse(payment, replacement=self.replacement(loan))
        self.assertEqual(response.status_code, 200, response.text)
        replacement_id = response.json()["reversal"]["replacement_payment_id"]
        replacement = self.client.get(
            f"/api/v1/payments/{replacement_id}", headers=self.headers
        ).json()
        self.assertEqual(replacement["correction_of_payment_id"], payment["id"])
        self.assertEqual(Decimal(replacement["amount"]), Decimal("20"))
        self.assertEqual(Decimal(self.schedule(loan)["interest_paid"]), Decimal("20"))
        self.assertEqual(Decimal(self.schedule(loan)["principal_paid"]), Decimal("0"))
        # Corrected payments can themselves be reversed, preserving the chain.
        self.assertEqual(self.reverse(replacement).status_code, 200)

    def test_wrong_borrower_correction_updates_both_loans(self):
        source, target = self.loan(), self.loan()
        payment = self.pay(source)
        response = self.reverse(payment, replacement=self.replacement(target))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(Decimal(self.schedule(source)["interest_paid"]), Decimal("0"))
        self.assertEqual(Decimal(self.schedule(target)["interest_paid"]), Decimal("20"))

    def test_invalid_replacement_rolls_back_every_change(self):
        loan = self.loan()
        payment = self.pay(loan)
        before = self.schedule(loan)
        response = self.reverse(payment, replacement=self.replacement(loan, "9999.00"))
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.schedule(loan), before)
        restored = self.client.get(
            f"/api/v1/payments/{payment['id']}", headers=self.headers
        ).json()
        self.assertEqual(restored, payment)
        with SessionLocal() as db:
            self.assertIsNone(
                db.scalar(
                    select(PaymentReversal).where(
                        PaymentReversal.payment_id == UUID(payment["id"])
                    )
                )
            )
            self.assertEqual(
                len(
                    db.scalars(
                        select(AuditLog).where(
                            AuditLog.entity_id == UUID(payment["id"])
                        )
                    ).all()
                ),
                1,
            )

    def test_full_payoff_reopens_closed_loan(self):
        loan = self.loan()
        payment = self.pay(loan, "130.00")
        self.assertEqual(self.reverse(payment).status_code, 200)
        result = self.client.get(
            f"/api/v1/borrowers/{loan['borrower_id']}/loans", headers=self.headers
        ).json()
        self.assertEqual(
            next(row for row in result if row["id"] == loan["id"])["status"], "active"
        )

    def test_reopening_second_active_loan_is_rejected_atomically(self):
        loan = self.loan()
        payment = self.pay(loan, "130.00")
        self.loan(borrower_id=loan["borrower_id"])
        response = self.reverse(payment)
        self.assertEqual(response.status_code, 409, response.text)
        original = self.client.get(
            f"/api/v1/payments/{payment['id']}", headers=self.headers
        ).json()
        self.assertEqual(original["status"], "recorded")
        self.assertEqual(self.schedule(loan)["status"], "paid")

    def test_duplicate_and_concurrent_reversals_apply_once(self):
        loan = self.loan()
        payment = self.pay(loan)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda _: self.reverse(payment).status_code, range(2))
            )
        self.assertEqual(sorted(results), [200, 409])
        self.assertEqual(self.reverse(payment).status_code, 409)
        self.assertEqual(Decimal(self.schedule(loan)["interest_paid"]), Decimal("0"))

    def test_concurrent_recording_and_reversal_do_not_lose_updates(self):
        loan = self.loan()
        payment = self.pay(loan)
        with ThreadPoolExecutor(max_workers=2) as pool:
            reversal = pool.submit(self.reverse, payment)
            recording = pool.submit(self.pay, loan, "20.00")
            self.assertEqual(reversal.result().status_code, 200)
            later = recording.result()
        item = self.schedule(loan)
        self.assertEqual(
            Decimal(item["interest_paid"]) + Decimal(item["principal_paid"]),
            Decimal("20"),
        )
        self.assertEqual(
            sum(Decimal(a["amount"]) for a in later["allocations"]), Decimal("20")
        )

    def test_staff_cannot_reverse_and_unauthenticated_cannot_read(self):
        loan = self.loan()
        payment = self.pay(loan)
        email = f"staff-{uuid4()}@example.com"
        with SessionLocal() as db:
            db.add(
                User(
                    full_name="Staff",
                    email=email,
                    password_hash=hash_password("staff-password"),
                    role="staff",
                    is_active=True,
                )
            )
            db.commit()
        login = self.client.post(
            "/api/v1/auth/login", json={"email": email, "password": "staff-password"}
        ).json()
        headers = {"Authorization": f"Bearer {login['access_token']}"}
        self.assertEqual(self.reverse(payment, headers=headers).status_code, 403)
        self.assertEqual(
            self.client.get(
                f"/api/v1/payments/{payment['id']}", headers=headers
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/v1/payments/").status_code, 401)

    def test_blank_reason_invalid_precision_and_actor_spoof_are_rejected(self):
        loan = self.loan()
        payment = self.pay(loan)
        for payload in [
            {"reason": "  "},
            {"reason": "Valid", "reversed_by_user_id": str(uuid4())},
            {"reason": "Valid", "replacement": self.replacement(loan, "1.001")},
        ]:
            response = self.client.post(
                f"/api/v1/payments/{payment['id']}/reverse",
                headers=self.headers,
                json=payload,
            )
            self.assertEqual(response.status_code, 422, response.text)

    def test_backdated_payment_preserves_original_date_and_reverses_today(self):
        loan = self.loan(start_date=date.today() - timedelta(days=5))
        payment = self.pay(loan, payment_date=date.today() - timedelta(days=2))
        request = self.replacement(loan)
        request["payment_date"] = payment["payment_date"]
        response = self.reverse(payment, replacement=request)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["payment_date"], payment["payment_date"])
        self.assertEqual(result["reversal"]["effective_date"], date.today().isoformat())
        replacement = self.client.get(
            f"/api/v1/payments/{result['reversal']['replacement_payment_id']}",
            headers=self.headers,
        ).json()
        self.assertEqual(replacement["payment_date"], payment["payment_date"])
        self.assertTrue(replacement["is_backdated"])

    def test_late_charge_components_restore_without_duplicate_charge(self):
        loan = self.loan(start_date=date.today() - timedelta(days=80))
        payment = self.pay(loan, "50.00")
        self.assertTrue(
            any(
                a["allocation_type"] == "late_charge_interest"
                for a in payment["allocations"]
            )
        )
        with SessionLocal() as db:
            charge = db.scalar(
                select(LateCharge).where(LateCharge.loan_id == UUID(loan["id"]))
            )
            original_id, principal, accrued = (
                charge.id,
                charge.charge_principal_amount,
                charge.accrued_interest_amount,
            )
        response = self.reverse(payment)
        self.assertEqual(response.status_code, 200, response.text)
        with SessionLocal() as db:
            charges = db.scalars(
                select(LateCharge).where(LateCharge.loan_id == UUID(loan["id"]))
            ).all()
            self.assertEqual(len(charges), 1)
            charge = charges[0]
            self.assertEqual(charge.id, original_id)
            self.assertEqual(charge.charge_principal_amount, principal)
            self.assertEqual(charge.accrued_interest_amount, accrued)
            self.assertEqual(charge.principal_paid, Decimal("0"))
            self.assertEqual(charge.interest_paid, Decimal("0"))

    def test_waiver_is_not_reversed_as_a_payment(self):
        loan = self.loan()
        with SessionLocal() as db:
            item = db.scalar(
                select(RepaymentScheduleItem).where(
                    RepaymentScheduleItem.loan_id == UUID(loan["id"])
                )
            )
            item.waived_amount = Decimal("5.00")
            db.commit()
        payment = self.pay(loan, "125.00")
        self.assertEqual(self.reverse(payment).status_code, 200)
        item = self.schedule(loan)
        self.assertEqual(Decimal(item["waived_amount"]), Decimal("5"))
        self.assertEqual(Decimal(item["principal_paid"]), Decimal("0"))

    def test_history_keeps_reversed_payments_but_recent_collections_exclude_them(self):
        loan = self.loan()
        payment = self.pay(loan)
        self.assertEqual(self.reverse(payment).status_code, 200)
        history = self.client.get(
            f"/api/v1/payments/?loan_id={loan['id']}", headers=self.headers
        ).json()
        self.assertEqual([row["id"] for row in history], [payment["id"]])
        self.assertEqual(history[0]["status"], "reversed")
        recent = self.client.get(
            "/api/v1/reports/recent-payments?limit=100", headers=self.headers
        ).json()
        self.assertNotIn(payment["id"], [row["id"] for row in recent])

    def test_reversal_unknown_payment_returns_404(self):
        response = self.reverse({"id": str(uuid4())})
        self.assertEqual(response.status_code, 404)
