"""Duties can be marked done one due date at a time, and an unmarked one stays overdue.

Adds duty_instances (one row per due date someone marked done, with who and when) and
duties.tracked_from (the first due date that counts). Existing duties count from today, so
nothing already past becomes overdue. Both are additive: the previous release ignores them.

Revision ID: 0027
Revises: 0026
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | Sequence[str] | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("duty_instances",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def upgrade() -> None:
    op.add_column("duties", sa.Column("tracked_from", sa.Date(), nullable=True))
    op.execute("UPDATE duties SET tracked_from = CURRENT_DATE")
    op.create_table(
        "duty_instances",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.Integer(), nullable=False),
        sa.Column("duty_id", sa.Integer(), nullable=False),
        sa.Column("due", sa.Date(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_by_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["community_id"], ["communities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["duty_id"], ["duties.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["completed_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("duty_id", "due"),
    )
    op.create_index("ix_duty_instances_community_id", "duty_instances", ["community_id"])
    op.create_index("ix_duty_instances_duty_id", "duty_instances", ["duty_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE duty_instances ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE duty_instances FORCE ROW LEVEL SECURITY")
        op.execute(
            "CREATE POLICY community_isolation ON duty_instances "
            f"USING ({POLICY}) WITH CHECK ({POLICY})"
        )


def downgrade() -> None:
    op.drop_index("ix_duty_instances_duty_id", table_name="duty_instances")
    op.drop_index("ix_duty_instances_community_id", table_name="duty_instances")
    op.drop_table("duty_instances")
    op.drop_column("duties", "tracked_from")
