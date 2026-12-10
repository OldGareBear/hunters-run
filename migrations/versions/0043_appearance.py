"""Each person's own choice of light or dark pages, kept on their account so it follows
them to every device: "device" (the default) follows the device's setting.

Revision ID: 0043
Revises: 0042
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0043"
down_revision: str | Sequence[str] | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("appearance", sa.String(10), nullable=False, server_default="device"),
    )


def downgrade() -> None:
    op.drop_column("users", "appearance")
