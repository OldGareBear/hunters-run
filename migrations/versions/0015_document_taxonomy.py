"""The document taxonomy (shared by every community) and each document's place in it.

Revision ID: 0015
Revises: 0014
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Community-owned tables. doc_categories is shared by every community, like communities.
TABLES = ("document_categories",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def _pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    categories = op.create_table(
        "doc_categories",
        sa.Column("key", sa.String(length=80), primary_key=True),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("parent_key", sa.String(length=80)),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("retired", sa.Boolean(), nullable=False),
    )
    # The taxonomy as it is now; the app adds later versions' categories itself.
    from app.taxonomy import CATEGORIES

    op.bulk_insert(
        categories,
        [
            {
                "key": c.key,
                "label": c.label,
                "description": c.description,
                "parent_key": c.group if c.is_leaf else None,
                "position": i,
                "retired": False,
            }
            for i, c in enumerate(CATEGORIES)
        ],
    )
    op.create_table(
        "document_categories",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "community_id",
            sa.Integer(),
            sa.ForeignKey("communities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            sa.Integer(),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "category_key",
            sa.String(length=80),
            sa.ForeignKey("doc_categories.key"),
            nullable=False,
        ),
        sa.Column("primary", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=10), nullable=False),
        sa.Column("confidence", sa.String(length=10), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.UniqueConstraint("document_id", "category_key"),
    )
    for col in ("community_id", "document_id", "category_key"):
        op.create_index(f"ix_document_categories_{col}", "document_categories", [col])
    with op.batch_alter_table("documents") as batch:
        batch.add_column(sa.Column("doc_date", sa.Date()))
        batch.add_column(
            sa.Column("sorted_by", sa.String(length=10), nullable=False, server_default="")
        )
        batch.add_column(
            sa.Column("sorted_version", sa.Integer(), nullable=False, server_default="0")
        )
        batch.add_column(
            sa.Column("sorted_sha256", sa.String(length=64), nullable=False, server_default="")
        )
        batch.add_column(sa.Column("sorted_at", sa.DateTime(timezone=True)))
    if _pg():
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY community_isolation ON {table} "
                f"USING ({POLICY}) WITH CHECK ({POLICY})"
            )


def downgrade() -> None:
    with op.batch_alter_table("documents") as batch:
        for col in ("sorted_at", "sorted_sha256", "sorted_version", "sorted_by", "doc_date"):
            batch.drop_column(col)
    op.drop_table("document_categories")
    op.drop_table("doc_categories")
