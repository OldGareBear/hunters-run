"""Document stores, and each community's own sealed passwords.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Community-owned tables this migration adds (row security, as in 0009).
TABLES = ("document_stores",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def _pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    with op.batch_alter_table("communities") as batch:
        batch.add_column(sa.Column("secrets", sa.Text(), nullable=False, server_default=""))
    op.create_table(
        "document_stores",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=40), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("secrets", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["community_id"], ["communities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_document_stores_community_id", "document_stores", ["community_id"])
    # Two stores may hold files with the same id: a document is its store's file.
    with op.batch_alter_table("documents") as batch:
        batch.drop_constraint("uq_documents_community_source_id", type_="unique")
        batch.create_unique_constraint(
            "uq_documents_community_source_source_id", ["community_id", "source", "source_id"]
        )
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
        batch.drop_constraint("uq_documents_community_source_source_id", type_="unique")
        batch.create_unique_constraint(
            "uq_documents_community_source_id", ["community_id", "source_id"]
        )
    op.drop_index("ix_document_stores_community_id", table_name="document_stores")
    op.drop_table("document_stores")
    with op.batch_alter_table("communities") as batch:
        batch.drop_column("secrets")
