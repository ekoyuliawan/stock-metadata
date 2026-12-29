"""rename_media_type_to_content_type

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-16 10:15:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

def upgrade() -> None:
    with op.batch_alter_table("generation_items") as batch_op:
        batch_op.alter_column(
            "media_type",
            new_column_name="content_type",
            existing_type=sa.String(length=24),
            existing_nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("generation_items") as batch_op:
        batch_op.alter_column(
            "content_type",
            new_column_name="media_type",
            existing_type=sa.String(length=24),
            existing_nullable=False,
        )
