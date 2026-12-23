"""Read again what the inbox couldn't verify, now that mail a board member's Gmail
auto-forwards is verified by its ARC chain (inbound_email.arc_vouched); and read each
community's newest monthly report again, so its journal entries (finances/extract
journal_debits) are there for the bank check.

Revision ID: 0058
Revises: 0057
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0058"
down_revision: str | Sequence[str] | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if context.is_offline_mode():
        return
    bind = op.get_bind()
    skips = sa.table("inbox_skips", sa.column("reason", sa.String))
    bind.execute(skips.delete().where(skips.c.reason == "the sender couldn't be verified"))
    reports = sa.table(
        "finance_reports",
        sa.column("id", sa.Integer),
        sa.column("community_id", sa.Integer),
        sa.column("status", sa.String),
        sa.column("attempts", sa.Integer),
        sa.column("error", sa.String),
        sa.column("period_end", sa.Date),
    )
    newest = (
        sa.select(reports.c.community_id, sa.func.max(reports.c.period_end).label("end"))
        .where(reports.c.status == "read")
        .group_by(reports.c.community_id)
        .subquery()
    )
    for community_id, end in bind.execute(sa.select(newest.c.community_id, newest.c.end)).all():
        bind.execute(
            reports.update()
            .where(
                reports.c.community_id == community_id,
                reports.c.period_end == end,
                reports.c.status == "read",
            )
            .values(status="new", attempts=0, error="")
        )


def downgrade() -> None:
    pass  # nothing to undo: skipped mail and the newest report are read again either way
