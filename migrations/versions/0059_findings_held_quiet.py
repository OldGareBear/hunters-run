"""A rejected finding stays quiet in later reports until its rejection runs out, unless
it gets worse: what it was when rejected (its level and amount, and the day), how long
the rejection holds, and which later copies it held quiet.

Revision ID: 0059
Revises: 0058
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0059"
down_revision: str | Sequence[str] | None = "0058"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("findings") as batch:
        batch.add_column(sa.Column("hold_until", sa.Date(), nullable=True))
        batch.add_column(sa.Column("rejected_on", sa.Date(), nullable=True))
        batch.add_column(
            sa.Column("rejected_level", sa.String(10), nullable=False, server_default="")
        )
        batch.add_column(sa.Column("rejected_amount", sa.Float(), nullable=True))
        batch.add_column(sa.Column("held", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("findings") as batch:
        for name in ("held", "rejected_amount", "rejected_level", "rejected_on", "hold_until"):
            batch.drop_column(name)
