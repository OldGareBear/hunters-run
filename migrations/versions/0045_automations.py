"""Automations written in plain words, and what each did with the mail it watched.

Revision ID: 0045
Revises: 0044
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0045"
down_revision: str | Sequence[str] | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("automations", "automation_runs")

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


def _user(name: str) -> sa.Column:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        index=True,
    )  # fmt: skip


def upgrade() -> None:
    op.create_table(
        "automations",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("wrote", sa.Text(), nullable=False),
        sa.Column("senders", sa.JSON(), nullable=False),
        sa.Column("test", sa.Text(), nullable=False),
        sa.Column("note_ask", sa.Text(), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("builtin", sa.String(40), nullable=False, server_default=""),
        sa.Column("approvals_left", sa.Integer(), nullable=False),
        _user("created_by_id"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("turned_on_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "automation_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column(
            "automation_id",
            sa.Integer(),
            sa.ForeignKey("automations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("message_key", sa.String(500), nullable=False),
        sa.Column("from_email", sa.String(320), nullable=False),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("status", sa.String(30), nullable=False, index=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("facts", sa.JSON(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("raw", sa.LargeBinary(), nullable=True),
        sa.Column("email_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _user("decided_by_id"),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("automation_id", "message_key"),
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
    op.drop_table("automation_runs")
    op.drop_table("automations")
