"""Remember which embedder made each passage's vector, and allow passages without one.

Search compares only vectors made by the embedder in use, so after a switch to Voyage the
old vectors are ignored until the worker re-embeds them. Existing rows get "" (made by the
development embedder, the only one used so far).

Revision ID: 0017
Revises: 0016
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("document_chunks") as batch:
        batch.add_column(
            sa.Column("embedding_model", sa.String(length=64), nullable=False, server_default="")
        )
        batch.alter_column("embedding", nullable=True)


def downgrade() -> None:
    op.execute("DELETE FROM document_chunks WHERE embedding IS NULL")
    with op.batch_alter_table("document_chunks") as batch:
        batch.alter_column("embedding", nullable=False)
        batch.drop_column("embedding_model")
