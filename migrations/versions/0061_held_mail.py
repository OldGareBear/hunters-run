"""Mail from someone on the People page that couldn't be verified is held for the board,
with who it's from and its subject, and can be accepted.

Revision ID: 0061
Revises: 0060
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0061"
down_revision: str | Sequence[str] | None = "0060"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("inbox_skips") as batch:
        batch.add_column(sa.Column("from_email", sa.String(320), nullable=False, server_default=""))
        batch.add_column(sa.Column("subject", sa.String(300), nullable=False, server_default=""))
        batch.add_column(sa.Column("accepted_by_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_foreign_key(
            "fk_inbox_skips_accepted_by", "users", ["accepted_by_id"], ["id"], ondelete="SET NULL"
        )
    # Mail turned away before now is read again, so what's from People-page senders is held.
    op.execute("DELETE FROM inbox_skips WHERE reason = 'the sender couldn''t be verified'")


def downgrade() -> None:
    with op.batch_alter_table("inbox_skips") as batch:
        batch.drop_constraint("fk_inbox_skips_accepted_by", type_="foreignkey")
        batch.drop_column("accepted_at")
        batch.drop_column("accepted_by_id")
        batch.drop_column("subject")
        batch.drop_column("from_email")
