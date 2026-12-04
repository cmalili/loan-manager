"""Serialize financial changes per borrower using PostgreSQL row locks."""

from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.borrower import Borrower


def lock_borrowers(db: Session, borrower_ids: Iterable[UUID]) -> None:
    # Cross-borrower corrections acquire locks in the same order to avoid deadlocks.
    # Locks last until commit/rollback; every financial writer uses this protocol.
    db.execute(
        select(Borrower.id)
        .where(Borrower.id.in_(set(borrower_ids)))
        .order_by(Borrower.id)
        .with_for_update()
    ).all()
