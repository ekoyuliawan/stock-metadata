"""google_sign_in

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-29 11:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The server defaults fill the settings row that is already there.
    with op.batch_alter_table("app_settings") as batch:
        batch.add_column(sa.Column("google_login_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("google_client_id", sa.String(length=255), nullable=False, server_default=""))
        batch.add_column(sa.Column("google_client_secret_encrypted", sa.Text(), nullable=False, server_default=""))
        batch.add_column(sa.Column("trial_credits_google_only", sa.Boolean(), nullable=False, server_default=sa.true()))
    # Both columns have existed since 0001 and were never filled. NULLs do not collide.
    op.create_index("uq_users_oauth", "users", ["oauth_provider", "oauth_sub"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_users_oauth", table_name="users")
    with op.batch_alter_table("app_settings") as batch:
        batch.drop_column("trial_credits_google_only")
        batch.drop_column("google_client_secret_encrypted")
        batch.drop_column("google_client_id")
        batch.drop_column("google_login_enabled")
