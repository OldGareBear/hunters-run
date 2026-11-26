"""What each HOA has paid: its monthly plan and setup help, as Stripe reported them.

Revision ID: 0030
Revises: 0029
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | Sequence[str] | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("community_billing",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def upgrade() -> None:
    op.create_table(
        "community_billing",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.String(length=255), nullable=False),
        sa.Column("subscription_id", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=40), nullable=False),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("setup_paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("setup_paid_cents", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["community_id"], ["communities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("community_id"),
    )
    op.create_index("ix_community_billing_community_id", "community_billing", ["community_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE community_billing ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE community_billing FORCE ROW LEVEL SECURITY")
        op.execute(
            "CREATE POLICY community_isolation ON community_billing "
            f"USING ({POLICY}) WITH CHECK ({POLICY})"
        )


def downgrade() -> None:
    op.drop_index("ix_community_billing_community_id", table_name="community_billing")
    op.drop_table("community_billing")
