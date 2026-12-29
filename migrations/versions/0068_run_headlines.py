"""A scheduled automation's run keeps a headline: one sentence that sums up its email,
shown above the email's lines and opening the report it keeps.

Revision ID: 0068
Revises: 0067
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0068"
down_revision: str | Sequence[str] | None = "0067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "automation_runs",
        sa.Column("headline", sa.Text(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("automation_runs", "headline")
