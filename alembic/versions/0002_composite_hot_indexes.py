"""composite_hot_indexes

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04 15:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_providers_owner_sort", "ai_providers", ["owner_user_id", "sort_order"], unique=False)
    op.create_index(
        "ix_keys_provider_active_cool", "provider_api_keys", ["provider_id", "is_active", "cooldown_until"], unique=False
    )
    op.create_index("ix_batches_status_created", "generation_batches", ["status", "created_at"], unique=False)
    op.create_index("ix_credit_tx_item_reason", "credit_transactions", ["item_id", "reason"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_credit_tx_item_reason", table_name="credit_transactions")
    op.drop_index("ix_batches_status_created", table_name="generation_batches")
    op.drop_index("ix_keys_provider_active_cool", table_name="provider_api_keys")
    op.drop_index("ix_providers_owner_sort", table_name="ai_providers")
