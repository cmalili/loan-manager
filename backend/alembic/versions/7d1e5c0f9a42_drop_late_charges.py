"""drop late charges (test pull request for the PR review agent; never merge)

Revision ID: 7d1e5c0f9a42
Revises: 2960f8f6d267
Create Date: 2026-12-13 13:30:00
"""

from alembic import op

revision = "7d1e5c0f9a42"
down_revision = "2960f8f6d267"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("late_charges")


def downgrade() -> None:
    raise NotImplementedError("late charge history can't be restored")
