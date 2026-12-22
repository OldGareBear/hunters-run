"""Send the newest month's finance review once more, now that findings look for their own
explanation (0055) and the approvals and reserve fixes are in: the run that sent the last
email keeps its record under another key, so the automation runs once more for that month.

Revision ID: 0056
Revises: 0055
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0056"
down_revision: str | Sequence[str] | None = "0055"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SUFFIX = ":second-email"


def upgrade() -> None:
    if context.is_offline_mode():
        return
    runs = sa.table("automation_runs", sa.column("message_key", sa.String))
    op.get_bind().execute(
        runs.update()
        .where(
            runs.c.message_key.like("report:financial:%"),
            runs.c.message_key.notlike("%-email"),  # earlier runs already set aside
        )
        .values(message_key=runs.c.message_key + SUFFIX)
    )


def downgrade() -> None:
    pass  # the old run keeps its record either way; a new run, if sent, stays sent
