"""The monthly finance review looks for an explanation of each finding before it's
written: the seeded automation, as each community has it, also reads the finding
explanations (finances/sources.EXPLAIN), and its words say so. An automation a board wrote
or rewrote itself is left as its board wrote it.

Revision ID: 0055
Revises: 0054
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0055"
down_revision: str | Sequence[str] | None = "0054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "Monthly finance review"
EXPLAIN = "finding_explanations"
OLD_WROTE_END = "and anything else worth knowing."
NEW_WROTE_END = (
    "and anything else worth knowing. Before it's written, look for an explanation of each "
    "finding in the board's email, minutes and documents."
)
OLD_ASK_END = "in plain words."
NEW_ASK_END = (
    "in plain words. A finding that the board's records explain is FYI: say in one line what "
    "explains it and where, and raise only what's still unexplained."
)


def _automations():
    return sa.table(
        "automations",
        sa.column("id", sa.Integer),
        sa.column("name", sa.String),
        sa.column("wrote", sa.Text),
        sa.column("reads", sa.JSON),
        sa.column("ask", sa.Text),
    )


def upgrade() -> None:
    if context.is_offline_mode():
        return
    t = _automations()
    bind = op.get_bind()
    for row in bind.execute(sa.select(t).where(t.c.name == NAME)).all():
        reads = row.reads if isinstance(row.reads, list) else json.loads(row.reads or "[]")
        if "budget_check" not in reads or EXPLAIN in reads:
            continue
        if not (row.wrote or "").endswith(OLD_WROTE_END):
            continue  # the board rewrote it: theirs to change
        bind.execute(
            t.update()
            .where(t.c.id == row.id)
            .values(
                reads=[*reads, EXPLAIN],
                wrote=row.wrote[: -len(OLD_WROTE_END)] + NEW_WROTE_END,
                ask=(row.ask[: -len(OLD_ASK_END)] + NEW_ASK_END)
                if (row.ask or "").endswith(OLD_ASK_END)
                else row.ask,
            )
        )


def downgrade() -> None:
    if context.is_offline_mode():
        return
    t = _automations()
    bind = op.get_bind()
    for row in bind.execute(sa.select(t).where(t.c.name == NAME)).all():
        reads = row.reads if isinstance(row.reads, list) else json.loads(row.reads or "[]")
        if EXPLAIN not in reads or not (row.wrote or "").endswith(NEW_WROTE_END):
            continue
        bind.execute(
            t.update()
            .where(t.c.id == row.id)
            .values(
                reads=[r for r in reads if r != EXPLAIN],
                wrote=row.wrote[: -len(NEW_WROTE_END)] + OLD_WROTE_END,
                ask=(row.ask[: -len(NEW_ASK_END)] + OLD_ASK_END)
                if (row.ask or "").endswith(NEW_ASK_END)
                else row.ask,
            )
        )
