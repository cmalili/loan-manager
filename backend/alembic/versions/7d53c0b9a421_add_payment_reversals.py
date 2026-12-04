"""Add durable payment reversal and correction links.

Revision ID: 7d53c0b9a421
Revises: 2960f8f6d267
"""

from alembic import op
import sqlalchemy as sa

revision = "7d53c0b9a421"
down_revision = "2960f8f6d267"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_reversals",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column(
            "payment_id",
            sa.UUID(),
            sa.ForeignKey("payments.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "replacement_payment_id",
            sa.UUID(),
            sa.ForeignKey("payments.id", ondelete="RESTRICT"),
            unique=True,
        ),
        sa.Column(
            "reversed_by_user_id",
            sa.UUID(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(reason)) > 0", name="ck_payment_reversals_reason"
        ),
        sa.CheckConstraint(
            "replacement_payment_id IS NULL OR replacement_payment_id <> payment_id",
            name="ck_payment_reversals_distinct_replacement",
        ),
    )


def downgrade() -> None:
    # Reversal history is financial evidence. Never silently drop populated history.
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM payment_reversals)")):
        raise RuntimeError(
            "Cannot downgrade: payment reversal history must be preserved"
        )
    op.drop_table("payment_reversals")
