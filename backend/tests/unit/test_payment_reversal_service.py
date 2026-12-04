from __future__ import annotations

import os
import unittest
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch
from uuid import uuid4

from pydantic import ValidationError

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.models.late_charge import LateCharge  # noqa: E402
from app.models.loan import Loan  # noqa: E402
from app.models.payment import Payment  # noqa: E402
from app.models.payment_allocation import PaymentAllocation  # noqa: E402
from app.models.repayment_schedule_item import RepaymentScheduleItem  # noqa: E402
from app.schemas.payment import PaymentReverse  # noqa: E402
from app.services.payment_reversal import (  # noqa: E402
    PaymentReversalConflictError,
    reverse_payment,
)


class PaymentReversalServiceTests(unittest.TestCase):
    """Reversal rules that do not need PostgreSQL; see tests/integration too."""

    def setUp(self) -> None:
        self.today = date.today()
        self.actor = MagicMock(id=uuid4(), role="admin", is_active=True)
        self.loan = Loan(
            id=uuid4(),
            borrower_id=uuid4(),
            created_by_user_id=self.actor.id,
            principal_amount=Decimal("100.00"),
            repayment_frequency="monthly",
            periodic_interest_rate=Decimal("30.00"),
            term_length=1,
            start_date=self.today - timedelta(days=70),
            end_date=self.today - timedelta(days=40),
            status="overdue",
            grace_period_days=7,
        )
        # Past due and past grace: once its payment is reversed it is overdue again.
        self.item = RepaymentScheduleItem(
            id=uuid4(),
            loan_id=self.loan.id,
            installment_number=1,
            due_date=self.today - timedelta(days=40),
            principal_due=Decimal("100.00"),
            interest_due=Decimal("30.00"),
            principal_paid=Decimal("20.00"),
            interest_paid=Decimal("30.00"),
            waived_amount=Decimal("0.00"),
            status="overdue",
        )
        # Paid in full before any accrual period completed, so accrual stopped at 0.
        self.charge = LateCharge(
            id=uuid4(),
            loan_id=self.loan.id,
            schedule_item_id=self.item.id,
            created_by_user_id=self.actor.id,
            trigger_date=self.item.due_date + timedelta(days=7),
            base_unpaid_amount=Decimal("130.00"),
            charge_rate=Decimal("10.00"),
            charge_principal_amount=Decimal("13.00"),
            accrued_interest_amount=Decimal("3.90"),
            principal_paid=Decimal("13.00"),
            interest_paid=Decimal("3.90"),
            waived_amount=Decimal("0.00"),
            interest_periods_accrued=0,
            status="paid",
        )
        self.payment = self.make_payment(
            Decimal("66.90"),
            [
                ("late_charge_interest", Decimal("3.90")),
                ("late_charge_principal", Decimal("13.00")),
                ("regular_interest", Decimal("30.00")),
                ("regular_principal", Decimal("20.00")),
            ],
        )
        self.db = MagicMock()
        self.db.refresh.side_effect = lambda *_: None
        self.db.get.side_effect = self.fake_get

    def fake_get(self, model, object_id):
        if model is Payment and object_id == self.payment.id:
            return self.payment
        if model is Loan and object_id == self.loan.id:
            return self.loan
        return None

    def make_payment(
        self, amount: Decimal, allocations: list[tuple[str, Decimal]]
    ) -> Payment:
        payment = Payment(
            id=uuid4(),
            loan_id=self.loan.id,
            borrower_id=self.loan.borrower_id,
            recorded_by_user_id=self.actor.id,
            amount=amount,
            payment_date=self.today - timedelta(days=30),
            is_backdated=True,
            status="recorded",
        )
        payment.loan = self.loan
        payment.allocations = [
            PaymentAllocation(
                id=uuid4(),
                payment_id=payment.id,
                loan_id=self.loan.id,
                schedule_item_id=(
                    self.item.id if allocation_type.startswith("regular_") else None
                ),
                late_charge_id=(
                    None if allocation_type.startswith("regular_") else self.charge.id
                ),
                allocation_type=allocation_type,
                amount=allocation_amount,
            )
            for allocation_type, allocation_amount in allocations
        ]
        return payment

    def reverse(self, request: PaymentReverse | None = None, **patches):
        targets = {
            "lock_borrowers": MagicMock(),
            "process_loan_overdue_state": MagicMock(),
            "list_schedule_items_for_loan": MagicMock(return_value=[self.item]),
            "list_late_charges_for_loan": MagicMock(return_value=[self.charge]),
            "record_audit_log": MagicMock(),
            "record_payment": MagicMock(),
        }
        targets.update(patches)
        self.mocks = targets
        patchers = [
            patch(f"app.services.payment_reversal.{name}", mock)
            for name, mock in targets.items()
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return reverse_payment(
            self.db,
            self.payment.id,
            request or PaymentReverse(reason="Recorded against the wrong loan"),
            actor=self.actor,
        )

    def test_reversal_restores_exact_paid_amounts_and_records_evidence(self) -> None:
        result = self.reverse()

        self.assertIs(result, self.payment)
        self.assertEqual(self.payment.status, "reversed")
        self.assertEqual(self.item.interest_paid, Decimal("0.00"))
        self.assertEqual(self.item.principal_paid, Decimal("0.00"))
        self.assertEqual(self.item.status, "overdue")
        self.assertEqual(self.charge.interest_paid, Decimal("0.00"))
        self.assertEqual(self.charge.principal_paid, Decimal("0.00"))
        self.assertEqual(self.charge.status, "outstanding")
        # Existing charge amounts are preserved, not recreated or increased.
        self.assertEqual(self.charge.charge_principal_amount, Decimal("13.00"))
        self.assertEqual(self.charge.accrued_interest_amount, Decimal("3.90"))
        # The period completed while the charge was paid is not charged later.
        self.assertEqual(self.charge.interest_periods_accrued, 1)
        # Original allocation rows remain as evidence.
        self.assertEqual(len(self.payment.allocations), 4)

        reversal = self.payment.reversal
        self.assertEqual(reversal.reversed_by_user_id, self.actor.id)
        self.assertEqual(reversal.reason, "Recorded against the wrong loan")
        self.assertEqual(reversal.effective_date, self.today)
        self.assertIsNone(reversal.replacement_payment)

        self.mocks["lock_borrowers"].assert_called_once_with(
            self.db, [self.loan.borrower_id]
        )
        for call in self.mocks["process_loan_overdue_state"].call_args_list:
            self.assertEqual(call.kwargs["as_of_date"], self.today)
        self.assertEqual(self.mocks["process_loan_overdue_state"].call_count, 2)
        audit_actions = [
            (call.kwargs["entity_type"], call.kwargs["action_type"])
            for call in self.mocks["record_audit_log"].call_args_list
        ]
        self.assertEqual(
            sorted(audit_actions),
            sorted(
                [
                    ("late_charge", "payment_reversal"),
                    ("schedule_item", "payment_reversal"),
                    ("payment", "reverse"),
                    ("payment_reversal", "create"),
                ]
            ),
        )
        self.mocks["record_payment"].assert_not_called()
        self.db.commit.assert_called_once()
        self.db.rollback.assert_not_called()

    def test_replacement_is_recorded_inside_the_same_transaction(self) -> None:
        replacement = Payment(
            id=uuid4(),
            loan_id=self.loan.id,
            borrower_id=self.loan.borrower_id,
            recorded_by_user_id=self.actor.id,
            amount=Decimal("20.00"),
            payment_date=self.payment.payment_date,
            status="recorded",
        )
        request = PaymentReverse(
            reason="Amount entered incorrectly",
            replacement={
                "loan_id": self.loan.id,
                "borrower_id": self.loan.borrower_id,
                "amount": "20.00",
                "payment_date": self.payment.payment_date.isoformat(),
            },
        )

        self.reverse(request, record_payment=MagicMock(return_value=replacement))

        record_call = self.mocks["record_payment"].call_args
        payment_in = record_call.args[1]
        self.assertEqual(payment_in.recorded_by_user_id, self.actor.id)
        self.assertEqual(payment_in.amount, Decimal("20.00"))
        self.assertEqual(payment_in.payment_date, self.payment.payment_date)
        self.assertEqual(
            record_call.kwargs,
            {"commit": False, "allocation_date": self.today, "process_overdue": False},
        )
        self.assertIs(self.payment.reversal.replacement_payment, replacement)
        self.db.commit.assert_called_once()

    def test_allocations_not_matching_payment_amount_fail_closed(self) -> None:
        self.payment.amount = Decimal("70.00")

        with self.assertRaisesRegex(PaymentReversalConflictError, "do not match"):
            self.reverse()

        self.assertEqual(self.item.interest_paid, Decimal("30.00"))
        self.assertEqual(self.charge.principal_paid, Decimal("13.00"))
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_allocation_exceeding_current_paid_amount_fails_closed(self) -> None:
        self.payment = self.make_payment(
            Decimal("30.00"), [("regular_interest", Decimal("30.00"))]
        )
        self.item.interest_paid = Decimal("10.00")

        with self.assertRaisesRegex(PaymentReversalConflictError, "inconsistent"):
            self.reverse()

        self.assertEqual(self.item.interest_paid, Decimal("10.00"))
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_allocation_to_missing_or_voided_late_charge_fails_closed(self) -> None:
        with self.assertRaisesRegex(PaymentReversalConflictError, "inconsistent"):
            self.reverse(list_late_charges_for_loan=MagicMock(return_value=[]))

        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()

    def test_ineligible_payment_or_loan_state_is_rejected(self) -> None:
        cases = {
            "already reversed": ("payment", "status", "reversed"),
            "voided": ("payment", "status", "voided"),
            "future dated": (
                "payment",
                "payment_date",
                date.today() + timedelta(days=1),
            ),
            "defaulted loan": ("loan", "status", "defaulted"),
            "restructured loan": ("loan", "status", "restructured"),
        }
        for label, (target, field, value) in cases.items():
            with self.subTest(label):
                self.setUp()
                setattr(getattr(self, target), field, value)

                with self.assertRaises(PaymentReversalConflictError):
                    self.reverse()

                self.assertEqual(self.item.interest_paid, Decimal("30.00"))
                self.db.rollback.assert_called_once()
                self.db.commit.assert_not_called()

    def test_only_active_admins_may_reverse(self) -> None:
        for role, is_active in [("staff", True), ("admin", False)]:
            with self.subTest(role=role, is_active=is_active):
                self.actor.role = role
                self.actor.is_active = is_active

                with self.assertRaises(PermissionError):
                    self.reverse()

                self.db.get.assert_not_called()
                self.db.commit.assert_not_called()


class PaymentReverseSchemaTests(unittest.TestCase):
    def replacement(self, **overrides) -> dict[str, object]:
        payload: dict[str, object] = {
            "loan_id": str(uuid4()),
            "borrower_id": str(uuid4()),
            "amount": "20.00",
            "payment_date": date.today().isoformat(),
        }
        payload.update(overrides)
        return payload

    def test_reason_is_trimmed_and_required(self) -> None:
        self.assertEqual(PaymentReverse(reason="  Typo  ").reason, "Typo")
        for reason in ["", "   "]:
            with self.subTest(reason=reason):
                with self.assertRaises(ValidationError):
                    PaymentReverse(reason=reason)

    def test_client_cannot_supply_actor_or_effective_date(self) -> None:
        for payload in [
            {"reason": "Typo", "reversed_by_user_id": str(uuid4())},
            {"reason": "Typo", "effective_date": date.today().isoformat()},
            {
                "reason": "Typo",
                "replacement": self.replacement(recorded_by_user_id=str(uuid4())),
            },
        ]:
            with self.subTest(fields=sorted(payload)):
                with self.assertRaises(ValidationError):
                    PaymentReverse.model_validate(payload)

    def test_replacement_amount_must_be_positive_with_two_decimals(self) -> None:
        for amount in ["0", "-1.00", "1.001"]:
            with self.subTest(amount=amount):
                with self.assertRaises(ValidationError):
                    PaymentReverse(
                        reason="Typo", replacement=self.replacement(amount=amount)
                    )


if __name__ == "__main__":
    unittest.main()
