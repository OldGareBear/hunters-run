"""Reports and their findings: an automation can keep a report of what it found for the
people it reaches to work through (make a finding a todo or a duty, reject it with a
reason, change its wording). The seeded monthly finance review keeps one for the
Treasurer; one a board wrote or rewrote itself is left as its board wrote it.

Revision ID: 0057
Revises: 0056
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0057"
down_revision: str | Sequence[str] | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("reports", "findings")
NAME = "Monthly finance review"
KEEP = "keep_report"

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


def _automations():
    return sa.table(
        "automations",
        sa.column("id", sa.Integer),
        sa.column("name", sa.String),
        sa.column("reads", sa.JSON),
        sa.column("does", sa.JSON),
        sa.column("recipients", sa.JSON),
    )


def _list(value) -> list:
    return value if isinstance(value, list) else json.loads(value or "[]")


def upgrade() -> None:
    op.create_table(
        "reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column(
            "automation_id",
            sa.Integer(),
            sa.ForeignKey("automations.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
        sa.Column(
            "run_id",
            sa.Integer(),
            sa.ForeignKey("automation_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("period", sa.String(500), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("owner", sa.String(80), nullable=False),
        sa.Column("editors", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("automation_id", "period"),
    )
    op.create_table(
        "findings",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column(
            "report_id",
            sa.Integer(),
            sa.ForeignKey("reports.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "automation_id",
            sa.Integer(),
            sa.ForeignKey("automations.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
        sa.Column("key", sa.String(200), nullable=False, index=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("level", sa.String(10), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("amount", sa.Float(), nullable=True),
        sa.Column("explanation", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False, index=True),
        sa.Column("reject_reason", sa.String(20), nullable=False, server_default=""),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("edited_title", sa.Text(), nullable=False, server_default=""),
        sa.Column("edited_detail", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "duty_id", sa.Integer(), sa.ForeignKey("duties.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column(
            "carried_from_id",
            sa.Integer(),
            sa.ForeignKey("findings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("history", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "decided_by_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("report_id", "key"),
    )
    if op.get_bind().dialect.name == "postgresql":
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY community_isolation ON {table} "
                f"USING ({POLICY}) WITH CHECK ({POLICY})"
            )
    if context.is_offline_mode():
        return
    t = _automations()
    bind = op.get_bind()
    for row in bind.execute(sa.select(t).where(t.c.name == NAME)).all():
        reads, does = _list(row.reads), _list(row.does)
        if "budget_check" not in reads or KEEP in does:
            continue
        if not any(str(g).startswith("office:") or g == "board" for g in _list(row.recipients)):
            continue
        bind.execute(t.update().where(t.c.id == row.id).values(does=[*does, KEEP]))


def downgrade() -> None:
    if not context.is_offline_mode():
        t = _automations()
        bind = op.get_bind()
        for row in bind.execute(sa.select(t).where(t.c.name == NAME)).all():
            does = _list(row.does)
            if KEEP in does:
                bind.execute(
                    t.update().where(t.c.id == row.id).values(does=[d for d in does if d != KEEP])
                )
    op.drop_table("findings")
    op.drop_table("reports")
