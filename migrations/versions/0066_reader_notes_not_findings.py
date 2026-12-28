"""The report reader's own notes on a monthly report are no longer findings: findings are
what the portal checked itself. Notes still open on a report are resolved, and its
written-up draft is cleared so it's built again from the findings that remain.

Revision ID: 0066
Revises: 0065
"""

from collections.abc import Sequence

from alembic import context, op

revision: str = "0066"
down_revision: str | Sequence[str] | None = "0065"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if context.is_offline_mode():
        return
    op.execute(
        "UPDATE reports SET draft = '' WHERE draft_edited = false AND id IN "
        "(SELECT report_id FROM findings WHERE key LIKE 'note-%' "
        "AND state IN ('open', 'explained'))"
    )
    op.execute(
        "UPDATE findings SET state = 'resolved', "
        "history = 'The reader''s own note, not a check the portal makes.' "
        "WHERE key LIKE 'note-%' AND state IN ('open', 'explained')"
    )


def downgrade() -> None:
    pass  # the notes come back as findings only if code raises them again
