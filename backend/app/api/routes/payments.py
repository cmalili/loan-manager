"""Payment API routes."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user, require_admin_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.payment import (
    PaymentContextRead,
    PaymentCreate,
    PaymentRead,
    PaymentReverse,
)
from app.services.payment import (
    BackdatedPaymentNotAllowedError,
    PaymentBorrowerNotFoundError,
    PaymentLoanNotFoundError,
    PaymentRecorderNotFoundError,
    PaymentValidationError,
    get_payment_context,
    record_payment,
)
from app.services.payment_reversal import (
    PaymentNotFoundError,
    PaymentReversalConflictError,
    get_payment,
    list_payments,
    reverse_payment,
)

router = APIRouter(prefix="/payments", tags=["payments"])


@router.get("/", response_model=list[PaymentRead])
def list_payments_endpoint(
    loan_id: UUID | None = None,
    borrower_id: UUID | None = None,
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[PaymentRead]:
    return list_payments(
        db, loan_id=loan_id, borrower_id=borrower_id, limit=limit, offset=offset
    )


@router.get("/context", response_model=PaymentContextRead)
def get_payment_context_endpoint(
    current_user: User = Depends(get_current_user),
) -> PaymentContextRead:
    return get_payment_context()


@router.get("/{payment_id}", response_model=PaymentRead)
def get_payment_endpoint(
    payment_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> PaymentRead:
    try:
        return get_payment(db, payment_id)
    except PaymentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{payment_id}/reverse", response_model=PaymentRead)
def reverse_payment_endpoint(
    payment_id: UUID,
    request: PaymentReverse,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_user),
) -> PaymentRead:
    try:
        return reverse_payment(db, payment_id, request, actor=current_user)
    except (
        PaymentNotFoundError,
        PaymentLoanNotFoundError,
        PaymentBorrowerNotFoundError,
    ) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PaymentReversalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PaymentValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/", response_model=PaymentRead, status_code=status.HTTP_201_CREATED)
def record_payment_endpoint(
    payment_in: PaymentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> PaymentRead:
    """Record a payment and apply allocations."""

    if current_user.id != payment_in.recorded_by_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authenticated user must match recorded_by_user_id",
        )

    try:
        return record_payment(db, payment_in)
    except (
        PaymentLoanNotFoundError,
        PaymentBorrowerNotFoundError,
        PaymentRecorderNotFoundError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except BackdatedPaymentNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except PaymentValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
