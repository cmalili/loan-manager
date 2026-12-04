"""Append-only evidence of a full payment reversal and optional correction."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base_class import Base


class PaymentReversal(Base):
    __tablename__ = "payment_reversals"
    __table_args__ = (
        CheckConstraint("length(trim(reason)) > 0", name="ck_payment_reversals_reason"),
        CheckConstraint(
            "replacement_payment_id IS NULL OR replacement_payment_id <> payment_id",
            name="ck_payment_reversals_distinct_replacement",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    replacement_payment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), unique=True
    )
    reversed_by_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    payment: Mapped["Payment"] = relationship(
        "Payment", foreign_keys=[payment_id], back_populates="reversal"
    )
    replacement_payment: Mapped["Payment | None"] = relationship(
        "Payment", foreign_keys=[replacement_payment_id], back_populates="correction"
    )
    reversed_by_user: Mapped["User"] = relationship("User")

    @property
    def reversed_by_name(self) -> str:
        return self.reversed_by_user.full_name
