"""Editions told apart by their text: a fingerprint of each document's wording and the
year its own first pages give. Documents already indexed are read by the worker.

Revision ID: 0021
Revises: 0020
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | Sequence[str] | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("fingerprint", sa.JSON(), nullable=True))
    op.add_column("documents", sa.Column("text_year", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "text_year")
    op.drop_column("documents", "fingerprint")
