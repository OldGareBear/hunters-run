"""Working a report through by talking to it: an editor can add context to a finding,
keep a correction to one report, and every step (said or done) is kept as a turn that
the write-up is rewritten from and that can be undone.

Revision ID: 0062
Revises: 0061
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0062"
down_revision: str | Sequence[str] | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("report_turns",)

# The same policy as every community's table (0009_communities).
POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def upgrade() -> None:
    with op.batch_alter_table("findings") as batch:
        batch.add_column(sa.Column("context", sa.Text(), nullable=False, server_default=""))
        batch.add_column(
            sa.Column("remember", sa.Boolean(), nullable=False, server_default=sa.true())
        )
    with op.batch_alter_table("reports") as batch:
        batch.add_column(
            sa.Column("written_from", sa.String(64), nullable=False, server_default="")
        )
    op.create_table(
        "report_turns",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "community_id",
            sa.Integer(),
            sa.ForeignKey("communities.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "report_id",
            sa.Integer(),
            sa.ForeignKey("reports.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("reply", sa.Text(), nullable=False),
        sa.Column(
            "finding_id",
            sa.Integer(),
            sa.ForeignKey("findings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("effects", sa.JSON(), nullable=False),
        sa.Column("before", sa.Text(), nullable=False),
        sa.Column("remember", sa.Boolean(), nullable=True),
        sa.Column("undone", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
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
    op.drop_table("report_turns")
    with op.batch_alter_table("reports") as batch:
        batch.drop_column("written_from")
    with op.batch_alter_table("findings") as batch:
        batch.drop_column("remember")
        batch.drop_column("context")
