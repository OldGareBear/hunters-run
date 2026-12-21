"""The monthly finance review: management's monthly reports kept from the inbox, the
messages looked at for them, and each month's review.

Revision ID: 0051
Revises: 0050
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0051"
down_revision: str | Sequence[str] | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("finance_scans", "finance_reports", "finance_reviews")

# The same policy as every community's table (0009_communities).
POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def _community() -> sa.Column:
    return sa.Column(
        "community_id",
        sa.Integer(),
        sa.ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


def upgrade() -> None:
    op.create_table(
        "finance_scans",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column("message_key", sa.String(600), nullable=False),
        sa.Column("outcome", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("community_id", "message_key"),
    )
    op.create_table(
        "finance_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column("message_id", sa.String(500), nullable=False),
        sa.Column("from_email", sa.String(320), nullable=False),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, index=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True, index=True),
        sa.Column("statement", sa.JSON(), nullable=False),
        sa.Column("error", sa.String(500), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("cost_micros", sa.Integer(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("community_id", "sha256"),
    )
    op.create_table(
        "finance_reviews",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column(
            "report_id",
            sa.Integer(),
            sa.ForeignKey("finance_reports.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("figures", sa.JSON(), nullable=False),
        sa.Column("take", sa.JSON(), nullable=False),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("sent_to", sa.Text(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cost_micros", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("community_id", "period_end"),
    )
    if op.get_bind().dialect.name == "postgresql":
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY community_isolation ON {table} "
                f"USING ({POLICY}) WITH CHECK ({POLICY})"
            )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
