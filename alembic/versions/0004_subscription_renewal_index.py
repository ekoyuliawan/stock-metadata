"""subscription_renewal_index

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-16 11:15:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_subscriptions_status_period_end",
        "subscriptions",
        ["status", "current_period_end"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_subscriptions_status_period_end", table_name="subscriptions")
