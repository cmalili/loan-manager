from __future__ import annotations

import os
import unittest
from datetime import date
from decimal import Decimal
from uuid import uuid4
from unittest.mock import patch

from fastapi import HTTPException, status

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.api.routes.payments import (  # noqa: E402
    get_payment_endpoint,
    list_payments_endpoint,
    record_payment_endpoint,
    reverse_payment_endpoint,
)
from app.schemas.payment import PaymentCreate, PaymentReverse  # noqa: E402
from app.services.payment import (  # noqa: E402
    BackdatedPaymentNotAllowedError,
    PaymentBorrowerNotFoundError,
    PaymentLoanNotFoundError,
    PaymentRecorderNotFoundError,
    PaymentValidationError,
)
from app.services.payment_reversal import (  # noqa: E402
    PaymentNotFoundError,
    PaymentReversalConflictError,
)


class PaymentRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake_db = object()
        self.current_user = None
        self.payment_payload = {
            "id": uuid4(),
            "loan_id": uuid4(),
            "borrower_id": uuid4(),
            "recorded_by_user_id": uuid4(),
            "amount": Decimal("100.00"),
            "payment_date": date(2026, 4, 11),
            "recorded_at": "2026-04-11T12:00:00Z",
            "payment_method": "cash",
            "reference_code": "PMT-001",
            "notes": "Test payment",
            "is_backdated": False,
            "status": "recorded",
            "created_at": "2026-04-11T12:00:00Z",
            "updated_at": "2026-04-11T12:00:00Z",
            "allocations": [],
        }
        self.current_user = type(
            "UserStub",
            (),
            {"id": self.payment_payload["recorded_by_user_id"], "role": "staff"},
        )()

    def make_payload(self) -> PaymentCreate:
        return PaymentCreate(
            loan_id=self.payment_payload["loan_id"],
            borrower_id=self.payment_payload["borrower_id"],
            recorded_by_user_id=self.payment_payload["recorded_by_user_id"],
            amount=Decimal("100.00"),
            payment_date=date(2026, 4, 11),
            payment_method="cash",
            reference_code="PMT-001",
            notes="Test payment",
        )

    def test_record_payment_returns_created_payment(self) -> None:
        payload = self.make_payload()

        with patch(
            "app.api.routes.payments.record_payment",
            return_value=self.payment_payload,
        ) as mock_record_payment:
            result = record_payment_endpoint(payload, self.fake_db, self.current_user)

        self.assertEqual(result["status"], "recorded")
        mock_record_payment.assert_called_once_with(self.fake_db, payload)

    def test_record_payment_returns_404_when_loan_missing(self) -> None:
        payload = self.make_payload()

        with patch(
            "app.api.routes.payments.record_payment",
            side_effect=PaymentLoanNotFoundError("Loan not found"),
        ):
            with self.assertRaises(HTTPException) as exc_info:
                record_payment_endpoint(payload, self.fake_db, self.current_user)

        self.assertEqual(exc_info.exception.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(exc_info.exception.detail, "Loan not found")

    def test_record_payment_returns_404_when_borrower_missing(self) -> None:
        payload = self.make_payload()

        with patch(
            "app.api.routes.payments.record_payment",
            side_effect=PaymentBorrowerNotFoundError("Borrower not found"),
        ):
            with self.assertRaises(HTTPException) as exc_info:
                record_payment_endpoint(payload, self.fake_db, self.current_user)

        self.assertEqual(exc_info.exception.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(exc_info.exception.detail, "Borrower not found")

    def test_record_payment_returns_404_when_user_missing(self) -> None:
        payload = self.make_payload()

        with patch(
            "app.api.routes.payments.record_payment",
            side_effect=PaymentRecorderNotFoundError("User not found"),
        ):
            with self.assertRaises(HTTPException) as exc_info:
                record_payment_endpoint(payload, self.fake_db, self.current_user)

        self.assertEqual(exc_info.exception.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(exc_info.exception.detail, "User not found")

    def test_record_payment_returns_400_on_validation_error(self) -> None:
        payload = self.make_payload()

        with patch(
            "app.api.routes.payments.record_payment",
            side_effect=PaymentValidationError(
                "Payment amount exceeds outstanding balance"
            ),
        ):
            with self.assertRaises(HTTPException) as exc_info:
                record_payment_endpoint(payload, self.fake_db, self.current_user)

        self.assertEqual(exc_info.exception.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            exc_info.exception.detail,
            "Payment amount exceeds outstanding balance",
        )

    def test_record_payment_returns_403_on_backdated_payment_restriction(self) -> None:
        payload = self.make_payload()

        with patch(
            "app.api.routes.payments.record_payment",
            side_effect=BackdatedPaymentNotAllowedError(
                "Only admin users may record backdated payments"
            ),
        ):
            with self.assertRaises(HTTPException) as exc_info:
                record_payment_endpoint(payload, self.fake_db, self.current_user)

        self.assertEqual(exc_info.exception.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            exc_info.exception.detail,
            "Only admin users may record backdated payments",
        )

    def test_record_payment_returns_403_on_authenticated_user_mismatch(self) -> None:
        payload = self.make_payload()
        other_user = type("UserStub", (), {"id": uuid4(), "role": "staff"})()

        with self.assertRaises(HTTPException) as exc_info:
            record_payment_endpoint(payload, self.fake_db, other_user)

        self.assertEqual(exc_info.exception.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            exc_info.exception.detail,
            "Authenticated user must match recorded_by_user_id",
        )

    def test_list_payments_passes_filters_and_pagination(self) -> None:
        loan_id, borrower_id = uuid4(), uuid4()

        with patch(
            "app.api.routes.payments.list_payments",
            return_value=[self.payment_payload],
        ) as mock_list_payments:
            result = list_payments_endpoint(
                loan_id=loan_id,
                borrower_id=borrower_id,
                limit=10,
                offset=20,
                db=self.fake_db,
                current_user=self.current_user,
            )

        self.assertEqual(result, [self.payment_payload])
        mock_list_payments.assert_called_once_with(
            self.fake_db,
            loan_id=loan_id,
            borrower_id=borrower_id,
            limit=10,
            offset=20,
        )

    def test_get_payment_returns_404_when_missing(self) -> None:
        with patch(
            "app.api.routes.payments.get_payment",
            side_effect=PaymentNotFoundError("Payment not found"),
        ):
            with self.assertRaises(HTTPException) as exc_info:
                get_payment_endpoint(uuid4(), self.fake_db, self.current_user)

        self.assertEqual(exc_info.exception.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(exc_info.exception.detail, "Payment not found")

    def test_reverse_payment_uses_authenticated_admin_as_actor(self) -> None:
        payment_id = uuid4()
        request = PaymentReverse(reason="Entered twice")
        admin = type("UserStub", (), {"id": uuid4(), "role": "admin"})()

        with patch(
            "app.api.routes.payments.reverse_payment",
            return_value=self.payment_payload,
        ) as mock_reverse_payment:
            result = reverse_payment_endpoint(payment_id, request, self.fake_db, admin)

        self.assertEqual(result, self.payment_payload)
        mock_reverse_payment.assert_called_once_with(
            self.fake_db, payment_id, request, actor=admin
        )

    def test_reverse_payment_maps_service_errors_to_http_status(self) -> None:
        request = PaymentReverse(reason="Entered twice")
        admin = type("UserStub", (), {"id": uuid4(), "role": "admin"})()
        cases = [
            (PaymentNotFoundError("Payment not found"), status.HTTP_404_NOT_FOUND),
            (PaymentLoanNotFoundError("Loan not found"), status.HTTP_404_NOT_FOUND),
            (
                PaymentBorrowerNotFoundError("Borrower not found"),
                status.HTTP_404_NOT_FOUND,
            ),
            (
                PaymentReversalConflictError("Already reversed"),
                status.HTTP_409_CONFLICT,
            ),
            (
                PaymentValidationError("Exceeds outstanding balance"),
                status.HTTP_400_BAD_REQUEST,
            ),
            (PermissionError("Admins only"), status.HTTP_403_FORBIDDEN),
        ]

        for error, expected_status in cases:
            with self.subTest(error=type(error).__name__):
                with patch(
                    "app.api.routes.payments.reverse_payment", side_effect=error
                ):
                    with self.assertRaises(HTTPException) as exc_info:
                        reverse_payment_endpoint(uuid4(), request, self.fake_db, admin)

                self.assertEqual(exc_info.exception.status_code, expected_status)
                self.assertEqual(exc_info.exception.detail, str(error))


if __name__ == "__main__":
    unittest.main()
