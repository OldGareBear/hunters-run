"""Steps of a duty: a duty can be dated from another duty's deadline.

Revision ID: 0035
Revises: 0034
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0035"
down_revision: str | Sequence[str] | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("duties") as batch:
        batch.add_column(sa.Column("parent_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("offset_days", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_duties_parent_id", "duties", ["parent_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_index("ix_duties_parent_id", ["parent_id"])


def downgrade() -> None:
    with op.batch_alter_table("duties") as batch:
        batch.drop_index("ix_duties_parent_id")
        batch.drop_constraint("fk_duties_parent_id", type_="foreignkey")
        batch.drop_column("offset_days")
        batch.drop_column("parent_id")
