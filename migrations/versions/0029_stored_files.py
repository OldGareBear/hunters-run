"""Files an HOA keeps with us: the portal's own document store.

Revision ID: 0029
Revises: 0028
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: str | Sequence[str] | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("stored_files",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def upgrade() -> None:
    op.create_table(
        "stored_files",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.Integer(), nullable=False),
        sa.Column("store_id", sa.Integer(), nullable=False),
        sa.Column("path_display", sa.String(length=1000), nullable=False),
        sa.Column("path_lower", sa.String(length=1000), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("storage_key", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["community_id"], ["communities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["store_id"], ["document_stores.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("store_id", "path_lower"),
    )
    op.create_index("ix_stored_files_community_id", "stored_files", ["community_id"])
    op.create_index("ix_stored_files_store_id", "stored_files", ["store_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE stored_files ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE stored_files FORCE ROW LEVEL SECURITY")
        op.execute(
            "CREATE POLICY community_isolation ON stored_files "
            f"USING ({POLICY}) WITH CHECK ({POLICY})"
        )


def downgrade() -> None:
    op.drop_index("ix_stored_files_store_id", table_name="stored_files")
    op.drop_index("ix_stored_files_community_id", table_name="stored_files")
    op.drop_table("stored_files")
