"""Read again the reports that couldn't be read on the first night: every model call to read
one was refused before it was sent (the SDK wouldn't wait on a long answer without
streaming), so their failed tries say nothing about the reports themselves.

Revision ID: 0053
Revises: 0052
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0053"
down_revision: str | Sequence[str] | None = "0052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if context.is_offline_mode():
        return
    reports = sa.table(
        "finance_reports",
        sa.column("status", sa.String),
        sa.column("attempts", sa.Integer),
        sa.column("error", sa.Text),
    )
    op.get_bind().execute(
        reports.update()
        .where(
            reports.c.status.in_(("new", "failed")), reports.c.error.like("%Streaming is required%")
        )
        .values(status="new", attempts=0, error="")
    )


def downgrade() -> None:
    pass  # nothing to undo: the reports are read again either way
