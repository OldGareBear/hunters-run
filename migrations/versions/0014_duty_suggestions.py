"""Duties the weekly review suggests adding to the calendar, and each look for them.

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("duty_suggestions", "duty_suggestion_runs")

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def _pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _community():
    return sa.Column(
        "community_id",
        sa.Integer(),
        sa.ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )


def _ts(name: str, nullable: bool = False):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "duty_suggestions",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column("key", sa.String(length=160), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("details", sa.Text(), nullable=False),
        sa.Column("repeat", sa.String(length=20), nullable=False),
        sa.Column("due", sa.Date(), nullable=False),
        sa.Column("owners", sa.JSON(), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("doc_ids", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        _ts("created_at"),
        _ts("decided_at", nullable=True),
        sa.Column("decided_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("duty_id", sa.Integer(), sa.ForeignKey("duties.id", ondelete="SET NULL")),
        sa.UniqueConstraint("community_id", "key"),
    )
    op.create_table(
        "duty_suggestion_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("mode", sa.String(length=20), nullable=False),
        sa.Column("added", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        _ts("ran_at"),
    )
    for table, col in (
        ("duty_suggestions", "community_id"),
        ("duty_suggestions", "status"),
        ("duty_suggestion_runs", "community_id"),
    ):
        op.create_index(f"ix_{table}_{col}", table, [col])
    if _pg():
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
