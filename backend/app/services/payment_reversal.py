"""Audited, current-date reversals without rewriting later allocations."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models.loan import Loan
from app.models.payment import Payment
from app.models.payment_reversal import PaymentReversal
from app.models.user import User
from app.schemas.payment import PaymentCreate, PaymentReverse
from app.services.audit import record_audit_log, snapshot_model
from app.services.financial_lock import lock_borrowers
from app.services.money import ZERO
from app.services.overdue import (
    completed_periods_since,
    process_loan_overdue_state,
    sync_late_charge_status,
    sync_schedule_item_status,
)
from app.services.payment import (
    PaymentLoanNotFoundError,
    list_late_charges_for_loan,
    list_schedule_items_for_loan,
    record_payment,
)


class PaymentNotFoundError(LookupError):
    """The requested payment does not exist."""


class PaymentReversalConflictError(ValueError):
    """Reversal cannot safely be applied to the current financial state."""


def get_payment(db: Session, payment_id: UUID) -> Payment:
    payment = db.get(Payment, payment_id)
    if payment is None:
        raise PaymentNotFoundError(f"Payment {payment_id} was not found")
    return payment


def list_payments(
    db: Session,
    *,
    loan_id: UUID | None = None,
    borrower_id: UUID | None = None,
    limit: int = 25,
    offset: int = 0,
) -> list[Payment]:
    statement = select(Payment).options(
        selectinload(Payment.allocations),
        selectinload(Payment.reversal).selectinload(PaymentReversal.reversed_by_user),
        selectinload(Payment.correction),
    )
    if loan_id is not None:
        statement = statement.where(Payment.loan_id == loan_id)
    if borrower_id is not None:
        statement = statement.where(Payment.borrower_id == borrower_id)
    return list(
        db.scalars(
            statement.order_by(Payment.recorded_at.desc(), Payment.id.desc())
            .offset(offset)
            .limit(limit)
        ).all()
    )


def _restore_allocations(
    db: Session, payment: Payment, *, today: date, actor: User
) -> None:
    items = {
        item.id: item for item in list_schedule_items_for_loan(db, payment.loan_id)
    }
    charges = {
        charge.id: charge for charge in list_late_charges_for_loan(db, payment.loan_id)
    }
    if sum((a.amount for a in payment.allocations), ZERO) != payment.amount:
        raise PaymentReversalConflictError(
            "Payment allocations do not match its amount; review required"
        )
    fields = {
        "regular_interest": "interest_paid",
        "regular_principal": "principal_paid",
        "late_charge_interest": "interest_paid",
        "late_charge_principal": "principal_paid",
    }
    touched = {}
    for allocation in payment.allocations:
        is_regular = allocation.allocation_type.startswith("regular_")
        target = (
            items.get(allocation.schedule_item_id)
            if is_regular
            else charges.get(allocation.late_charge_id)
        )
        field = fields.get(allocation.allocation_type)
        if (
            target is None
            or field is None
            or allocation.loan_id != payment.loan_id
            or allocation.amount <= ZERO
            or getattr(target, field) < allocation.amount
        ):
            raise PaymentReversalConflictError(
                "Payment allocations are inconsistent; review required"
            )
        if target.id not in touched:
            touched[target.id] = (
                target,
                snapshot_model(target),
                "schedule_item" if is_regular else "late_charge",
            )
        setattr(target, field, getattr(target, field) - allocation.amount)
        if not is_regular:
            # Restoring previously paid principal today must not accrue interest
            # for completed periods during which that principal was paid.
            target.interest_periods_accrued = max(
                target.interest_periods_accrued,
                completed_periods_since(
                    target.trigger_date,
                    as_of_date=today,
                    repayment_frequency=payment.loan.repayment_frequency,
                ),
            )
    for target, before, entity_type in touched.values():
        if entity_type == "schedule_item":
            sync_schedule_item_status(
                target,
                as_of_date=today,
                grace_period_days=payment.loan.grace_period_days,
            )
        else:
            sync_late_charge_status(target)
        record_audit_log(
            db,
            user_id=actor.id,
            entity_type=entity_type,
            entity_id=target.id,
            action_type="payment_reversal",
            before_state=before,
            after_state=snapshot_model(target),
        )


def reverse_payment(
    db: Session,
    payment_id: UUID,
    request: PaymentReverse,
    *,
    actor: User,
) -> Payment:
    """Commit the reversal, replacement, balances and audit as one transaction."""
    if actor.role != "admin" or not actor.is_active:
        raise PermissionError("Only active admin users may reverse payments")
    try:
        payment = get_payment(db, payment_id)
        loan = db.get(Loan, payment.loan_id)
        loans = {loan.id: loan}
        if request.replacement:
            replacement_loan = db.get(Loan, request.replacement.loan_id)
            if replacement_loan is None:
                raise PaymentLoanNotFoundError("Replacement loan was not found")
            loans[replacement_loan.id] = replacement_loan
        lock_borrowers(db, [item.borrower_id for item in loans.values()])
        db.refresh(payment)
        if payment.status != "recorded" or payment.reversal is not None:
            raise PaymentReversalConflictError(
                "This payment has already been reversed or voided"
            )
        for item in loans.values():
            db.refresh(item)
            if item.status not in {"active", "overdue", "closed"}:
                raise PaymentReversalConflictError(
                    "Reversals and corrections require active, overdue, or closed loans"
                )

        today = date.today()
        if payment.payment_date > today:
            raise PaymentReversalConflictError(
                "A future-dated payment requires manual review"
            )
        # Bring existing obligations to today before changing paid amounts.
        for item in loans.values():
            process_loan_overdue_state(
                db, item, as_of_date=today, created_by_user_id=actor.id
            )
        before_payment = snapshot_model(payment)
        _restore_allocations(db, payment, today=today, actor=actor)
        payment.status = "reversed"
        reversal = PaymentReversal(
            payment=payment,
            reversed_by_user_id=actor.id,
            reason=request.reason,
            effective_date=today,
        )
        db.add(reversal)
        db.flush()

        if request.replacement:
            replacement = record_payment(
                db,
                PaymentCreate(
                    **request.replacement.model_dump(), recorded_by_user_id=actor.id
                ),
                commit=False,
                allocation_date=today,
                process_overdue=False,
            )
            reversal.replacement_payment = replacement
            # Reconcile the replacement target first: it may close an active loan.
            loans = {
                replacement.loan_id: loans[replacement.loan_id],
                **{
                    key: value
                    for key, value in loans.items()
                    if key != replacement.loan_id
                },
            }

        for item in loans.values():
            process_loan_overdue_state(
                db, item, as_of_date=today, created_by_user_id=actor.id
            )
            if item.status == "closed":
                # Release the active index entry before another loan for the
                # same borrower reopens later in this atomic transaction.
                db.flush()
        # The existing partial unique index is the final guard; provide a useful
        # conflict instead of silently reopening a second active loan.
        for item in loans.values():
            if item.status == "active":
                others = db.scalars(
                    select(Loan).where(
                        Loan.borrower_id == item.borrower_id,
                        Loan.id != item.id,
                    )
                ).all()
                if any(other.status == "active" for other in others):
                    raise PaymentReversalConflictError(
                        "Reversal would create a second active loan for this borrower"
                    )

        db.flush()
        record_audit_log(
            db,
            user_id=actor.id,
            entity_type="payment",
            entity_id=payment.id,
            action_type="reverse",
            before_state=before_payment,
            after_state={
                **snapshot_model(payment),
                "reversal_id": str(reversal.id),
                "reason": request.reason,
                "replacement_payment_id": str(reversal.replacement_payment_id)
                if reversal.replacement_payment_id
                else None,
            },
        )
        record_audit_log(
            db,
            user_id=actor.id,
            entity_type="payment_reversal",
            entity_id=reversal.id,
            action_type="create",
            after_state=snapshot_model(reversal),
        )
        db.commit()
        db.refresh(payment)
        return payment
    except IntegrityError as exc:
        db.rollback()
        raise PaymentReversalConflictError(
            "The correction conflicts with current financial records; refresh and review the loan"
        ) from exc
    except Exception:
        db.rollback()
        raise
