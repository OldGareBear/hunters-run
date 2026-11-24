"""Board offices: each community's own list, and the offices each person holds.

Every existing community starts with President, Vice President, Secretary, Treasurer and
ARB member, which its admins can rename, add to or remove.

Revision ID: 0018
Revises: 0017
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import context, op

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("board_offices",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""

# A copy of app.services.offices.DEFAULT_OFFICES as it was when this ran.
DEFAULTS = (
    ("president", "President"),
    ("vice-president", "Vice President"),
    ("secretary", "Secretary"),
    ("treasurer", "Treasurer"),
    ("arb-member", "ARB member"),
)


def _pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("offices", sa.JSON(), nullable=False, server_default="[]"))
    offices = op.create_table(
        "board_offices",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=60), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["community_id"], ["communities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("community_id", "key"),
    )
    op.create_index("ix_board_offices_community_id", "board_offices", ["community_id"])
    if not context.is_offline_mode():  # offline (--sql) can't read the communities
        communities = sa.table("communities", sa.column("id", sa.Integer))
        now = datetime.now(UTC)
        rows = [
            {"community_id": cid, "key": k, "name": n, "position": i, "created_at": now}
            for (cid,) in op.get_bind().execute(sa.select(communities.c.id))
            for i, (k, n) in enumerate(DEFAULTS)
        ]
        if rows:
            op.bulk_insert(offices, rows)
    if _pg():
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY community_isolation ON {table} "
                f"USING ({POLICY}) WITH CHECK ({POLICY})"
            )


def downgrade() -> None:
    op.drop_index("ix_board_offices_community_id", table_name="board_offices")
    op.drop_table("board_offices")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("offices")
