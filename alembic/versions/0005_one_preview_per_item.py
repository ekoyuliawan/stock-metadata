"""one_preview_per_item

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-24 08:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Keep each Temporary Preview on its first Item; later duplicates lose only the reference.
    op.execute(
        sa.text(
            """
            UPDATE generation_items SET asset_id = NULL
            WHERE asset_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM generation_items AS earlier
                WHERE earlier.asset_id = generation_items.asset_id
                  AND (
                    earlier.created_at < generation_items.created_at
                    OR (earlier.created_at = generation_items.created_at AND earlier.id < generation_items.id)
                  )
            )
            """
        )
    )
    op.create_index("uq_items_asset_id", "generation_items", ["asset_id"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_items_asset_id", table_name="generation_items")
