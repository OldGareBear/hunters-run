"""Automations that run on a schedule and read what the portal knows, not only mail.

Revision ID: 0046
Revises: 0045
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0046"
down_revision: str | Sequence[str] | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("automations") as batch:
        batch.add_column(
            sa.Column("trigger", sa.String(20), nullable=False, server_default="email")
        )
        batch.add_column(sa.Column("schedule", sa.JSON(), nullable=False, server_default="{}"))
        batch.add_column(sa.Column("reads", sa.JSON(), nullable=False, server_default="[]"))
        batch.add_column(sa.Column("does", sa.JSON(), nullable=False, server_default="[]"))
        batch.add_column(sa.Column("recipients", sa.JSON(), nullable=False, server_default="[]"))
        batch.add_column(sa.Column("ask", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("automations") as batch:
        for name in ("ask", "recipients", "does", "reads", "schedule", "trigger"):
            batch.drop_column(name)
