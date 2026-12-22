"""Send the newest month's finance review once more: its first email counted a budget's
"approved" column as invoice approvals, so its figures were wrong. The calculations are
worked out again (calculate.CALC_VERSION), and the run that sent the wrong email keeps its
record under another key, so the automation runs once more for that month.

Revision ID: 0054
Revises: 0053
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0054"
down_revision: str | Sequence[str] | None = "0053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SUFFIX = ":first-email"


def upgrade() -> None:
    if context.is_offline_mode():
        return
    runs = sa.table("automation_runs", sa.column("message_key", sa.String))
    op.get_bind().execute(
        runs.update()
        .where(
            runs.c.message_key.like("report:financial:%"),
            runs.c.message_key.notlike(f"%{SUFFIX}"),
        )
        .values(message_key=runs.c.message_key + SUFFIX)
    )


def downgrade() -> None:
    pass  # the old run keeps its record either way; a second run, if sent, stays sent
