"""A new HOA's free first month: when it ends, and the emails sent about it.

Revision ID: 0032
Revises: 0031
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: str | Sequence[str] | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = ("trial_ends_at", "trial_reminded_at", "trial_end_noticed_at", "keep_asked_at")


def upgrade() -> None:
    with op.batch_alter_table("community_billing") as batch:
        for name in COLUMNS:
            batch.add_column(sa.Column(name, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("community_billing") as batch:
        for name in reversed(COLUMNS):
            batch.drop_column(name)
