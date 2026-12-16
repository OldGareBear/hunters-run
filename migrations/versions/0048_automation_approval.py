"""The approval step on an automation, set by its words: first N, always, or none.

Revision ID: 0048
Revises: 0047
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0048"
down_revision: str | Sequence[str] | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Every automation so far had the default: its first sends wait for a board member's
    # yes (AUTOMATIONS_FIRST_APPROVALS, 2 unless set).
    with op.batch_alter_table("automations") as batch:
        batch.add_column(
            sa.Column("approval", sa.String(10), nullable=False, server_default="first")
        )
        batch.add_column(
            sa.Column("approval_count", sa.Integer(), nullable=False, server_default="2")
        )


def downgrade() -> None:
    with op.batch_alter_table("automations") as batch:
        batch.drop_column("approval_count")
        batch.drop_column("approval")
