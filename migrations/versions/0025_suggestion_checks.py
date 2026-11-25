"""Suggestions checked again: when, what was found, and whether a person kept one.

Revision ID: 0025
Revises: 0024
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | Sequence[str] | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("duty_suggestions") as batch:
        batch.add_column(sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("review_note", sa.Text(), server_default="", nullable=False))
        batch.add_column(sa.Column("review_doc_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("kept_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("duty_suggestions") as batch:
        batch.drop_column("kept_at")
        batch.drop_column("review_doc_id")
        batch.drop_column("review_note")
        batch.drop_column("checked_at")
