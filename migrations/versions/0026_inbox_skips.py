"""Inbox reads remember the messages they skipped, so they aren't downloaded every hour.

Revision ID: 0026
Revises: 0025
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | Sequence[str] | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("inbox_skips",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def upgrade() -> None:
    op.create_table(
        "inbox_skips",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.Integer(), nullable=False),
        sa.Column("message_key", sa.String(length=500), nullable=False),
        sa.Column("reason", sa.String(length=100), nullable=False),
        sa.Column("staff", sa.String(length=64), nullable=False),
        sa.Column("skipped_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["community_id"], ["communities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("community_id", "message_key"),
    )
    op.create_index("ix_inbox_skips_community_id", "inbox_skips", ["community_id"])
    op.create_index("ix_inbox_skips_skipped_at", "inbox_skips", ["skipped_at"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE inbox_skips ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE inbox_skips FORCE ROW LEVEL SECURITY")
        op.execute(
            "CREATE POLICY community_isolation ON inbox_skips "
            f"USING ({POLICY}) WITH CHECK ({POLICY})"
        )


def downgrade() -> None:
    op.drop_index("ix_inbox_skips_skipped_at", table_name="inbox_skips")
    op.drop_index("ix_inbox_skips_community_id", table_name="inbox_skips")
    op.drop_table("inbox_skips")
