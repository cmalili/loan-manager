"""Fill a staging database with obviously fake data (ops item 10).

The containers server runs this after a deploy's migrations, so the smoke test
always has borrowers, loans, payments and overdue installments to look at
(docs/ops/containers.md). It goes through the same services the API uses, so
every business rule applies and every change is in the audit log.

It refuses to run unless APP_ENV=staging, and adds nothing if the database
already has borrowers. The records are made by SEED_USER_EMAIL, an active
admin (backdated payments need one), normally the staging smoke-test user.

    APP_ENV=staging DATABASE_URL=... SEED_USER_EMAIL=... python scripts/seed_staging.py
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

# Refuse before importing the app: its settings refuse to load in production
# without production secrets, which would hide this clearer message.
if __name__ == "__main__" and os.getenv("APP_ENV", "").strip().lower() != "staging":
    print("Refusing: seed_staging.py runs only with APP_ENV=staging.", file=sys.stderr)
    raise SystemExit(2)

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.models.borrower import Borrower  # noqa: E402
from app.models.user import User  # noqa: E402
from app.schemas.borrower import BorrowerCreate  # noqa: E402
from app.schemas.loan import LoanCreate  # noqa: E402
from app.schemas.payment import PaymentCreate  # noqa: E402
from app.services.borrower import create_borrower  # noqa: E402
from app.services.loan import create_loan, list_loan_schedule_items  # noqa: E402
from app.services.overdue import process_overdue_loans  # noqa: E402
from app.services.payment import record_payment  # noqa: E402
from app.services.repayment_schedule import add_months  # noqa: E402
from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

FAKE_NOTE = "Fake staging data (scripts/seed_staging.py)."


@dataclass(frozen=True)
class FakeBorrower:
    full_name: str
    phone_number: str | None
    status: str = "active"


# Names say they are fake; 555-01xx numbers are reserved for fiction.
BORROWERS = (
    FakeBorrower("Staging Borrower 01 (fake)", "+1-555-0101"),
    FakeBorrower("Staging Borrower 02 (fake)", "+1-555-0102"),
    FakeBorrower("Staging Borrower 03 (fake)", "+1-555-0103"),
    FakeBorrower("Staging Borrower 04 (fake)", "+1-555-0104"),
    FakeBorrower("Staging Borrower 05 (fake)", "+1-555-0105"),
    FakeBorrower("Staging Borrower 06 (fake)", None),  # phone numbers are optional
    FakeBorrower("Staging Borrower 07 (fake)", "+1-555-0107"),
    FakeBorrower("Staging Borrower 08 (fake)", "+1-555-0108", status="inactive"),
)


@dataclass
class SeedSummary:
    borrowers: int = 0
    loans: int = 0
    payments: int = 0
    overdue_items: int = 0
    late_charges: int = 0

    def __str__(self) -> str:
        return (
            f"Seeded {self.borrowers} borrowers, {self.loans} loans and "
            f"{self.payments} payments; {self.overdue_items} installments overdue, "
            f"{self.late_charges} late charges."
        )


class SeedRefused(RuntimeError):
    """The seed would run in the wrong place or as the wrong user."""


def seed_user(db: Session, email: str) -> User:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or user.role != "admin" or not user.is_active:
        raise SeedRefused(
            f"{email} must be an active admin user (scripts/create_admin.py)"
        )
    return user


def has_data(db: Session) -> bool:
    return (db.scalar(select(func.count()).select_from(Borrower)) or 0) > 0


def pay_installments(
    db: Session, loan, user: User, count: int, summary: SeedSummary
) -> None:
    """Pay the first `count` installments in full, each on its due date."""

    for item in list_loan_schedule_items(db, loan.id)[:count]:
        record_payment(
            db,
            PaymentCreate(
                loan_id=loan.id,
                borrower_id=loan.borrower_id,
                recorded_by_user_id=user.id,
                amount=item.principal_due + item.interest_due,
                payment_date=item.due_date,
                payment_method="cash",
                notes=FAKE_NOTE,
            ),
        )
        summary.payments += 1


def seed(db: Session, *, user: User, today: date) -> SeedSummary:
    """Borrowers in every state the smoke test and the screens show."""

    summary = SeedSummary()
    borrowers = []
    for number, fake in enumerate(BORROWERS, start=1):
        borrowers.append(
            create_borrower(
                db,
                BorrowerCreate(
                    full_name=fake.full_name,
                    phone_number=fake.phone_number,
                    external_id_number=f"FAKE-{number:04d}",
                    address=f"{100 + number} Example Lane, Testville",
                    notes=FAKE_NOTE,
                    status=fake.status,
                ),
                acting_user_id=user.id,
            )
        )
        summary.borrowers += 1

    def loan(borrower, frequency, principal, term, start, status="active"):
        created = create_loan(
            db,
            LoanCreate(
                borrower_id=borrower.id,
                created_by_user_id=user.id,
                principal_amount=Decimal(principal),
                repayment_frequency=frequency,
                term_length=term,
                start_date=start,
                status=status,
                notes=FAKE_NOTE,
            ),
        )
        summary.loans += 1
        return created

    # Up to date: weekly, two of three due installments paid on time.
    current = loan(borrowers[0], "weekly", "500.00", 8, today - timedelta(days=21))
    pay_installments(db, current, user, 2, summary)

    # Monthly, the first installment paid, the second due about now.
    monthly = loan(borrowers[1], "monthly", "1200.00", 4, add_months(today, -2))
    pay_installments(db, monthly, user, 1, summary)

    # Behind: every weekly installment due, nothing paid (overdue, late charges).
    loan(borrowers[2], "weekly", "300.00", 6, today - timedelta(days=42))

    # Paid in part today: the payment goes to late charges first.
    partial = loan(borrowers[3], "monthly", "800.00", 3, add_months(today, -3))
    record_payment(
        db,
        PaymentCreate(
            loan_id=partial.id,
            borrower_id=partial.borrower_id,
            recorded_by_user_id=user.id,
            amount=Decimal("100.00"),
            payment_date=today,
            payment_method="bank_transfer",
            notes=FAKE_NOTE,
        ),
    )
    summary.payments += 1

    # Not started yet.
    loan(
        borrowers[4], "monthly", "1000.00", 2, today + timedelta(days=7), status="draft"
    )

    # The borrower without a phone number has a loan too, so screens and the
    # smoke test meet that case.
    loan(borrowers[5], "weekly", "250.00", 4, today - timedelta(days=10))

    result = process_overdue_loans(db, as_of_date=today, created_by_user_id=user.id)
    summary.overdue_items = result.schedule_items_marked_overdue
    summary.late_charges = result.late_charges_created
    return summary


def main() -> int:
    if os.getenv("APP_ENV", "").strip().lower() != "staging":
        print(
            "Refusing: seed_staging.py runs only with APP_ENV=staging.", file=sys.stderr
        )
        return 2
    email = os.getenv("SEED_USER_EMAIL", "").strip()
    if not email:
        print(
            "Set SEED_USER_EMAIL to the admin who makes the records.", file=sys.stderr
        )
        return 2

    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        user = seed_user(db, email)
        if has_data(db):
            print("The database already has borrowers; nothing added.")
            return 0
        print(seed(db, user=user, today=date.today()))
        return 0
    except SeedRefused as err:
        print(f"Refusing: {err}", file=sys.stderr)
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
