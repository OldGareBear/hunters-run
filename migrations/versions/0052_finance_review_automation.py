"""Automations can show calculations as tables, and each community gets the monthly
finance review as an automation it can read, rewrite, pause or turn off.

The review is an ordinary scheduled automation: it runs when management's monthly
financial report reaches the board's email, reads the report and the portal's
calculations on it, and emails whoever holds the Treasurer office.

Revision ID: 0052
Revises: 0051
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import context, op

revision: str = "0052"
down_revision: str | Sequence[str] | None = "0051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "Monthly finance review"
WROTE = (
    "When management's monthly financial report reaches the board's email, read it with "
    "the portal's comparison to the adopted budget, its check of cash, reconciliations and "
    "runway, its check of payments against the board's approvals, and its look at reserves "
    "and arrears. Email the Treasurer what needs a look, what to ask management, and "
    "anything else worth knowing."
)
ASK = (
    "Tell the treasurer how the association's money stands this month. Start with anything "
    "that needs the treasurer now, like money below zero at the bank, a reconciliation that's "
    "off, a budget line over budget or a payment with no approval; then the questions worth "
    "asking management; then anything else worth knowing. Say what each means and what to "
    "do about it, in plain words."
)
READS = ["financial_report", "budget_check", "cash_check", "payments_check", "reserves_check"]


def upgrade() -> None:
    with op.batch_alter_table("automation_runs") as batch:
        batch.add_column(sa.Column("tables", sa.JSON(), nullable=False, server_default="[]"))
    if context.is_offline_mode():  # offline (--sql) can't read the communities
        return
    communities = sa.table("communities", sa.column("id", sa.Integer))
    automations = sa.table(
        "automations",
        sa.column("community_id", sa.Integer),
        sa.column("name", sa.String),
        sa.column("wrote", sa.Text),
        sa.column("senders", sa.JSON),
        sa.column("test", sa.Text),
        sa.column("note_ask", sa.Text),
        sa.column("action", sa.String),
        sa.column("status", sa.String),
        sa.column("builtin", sa.String),
        sa.column("approvals_left", sa.Integer),
        sa.column("trigger", sa.String),
        sa.column("schedule", sa.JSON),
        sa.column("reads", sa.JSON),
        sa.column("does", sa.JSON),
        sa.column("recipients", sa.JSON),
        sa.column("ask", sa.Text),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("turned_on_at", sa.DateTime(timezone=True)),
    )
    bind = op.get_bind()
    now = datetime.now(UTC)
    for (community_id,) in bind.execute(sa.select(communities.c.id)).all():
        bind.execute(
            automations.insert().values(
                community_id=community_id,
                name=NAME,
                wrote=WROTE,
                senders=[],
                test="",
                note_ask="",
                action="scheduled",
                status="on",
                builtin="",
                approvals_left=0,
                trigger="schedule",
                schedule={"every": "report", "report": "financial"},
                reads=READS,
                does=["email"],
                recipients=["office:treasurer"],
                ask=ASK,
                created_at=now,
                turned_on_at=now,
            )
        )


def downgrade() -> None:
    automations = sa.table(
        "automations", sa.column("name", sa.String), sa.column("action", sa.String)
    )
    if not context.is_offline_mode():
        op.get_bind().execute(
            automations.delete().where(
                automations.c.name == NAME, automations.c.action == "scheduled"
            )
        )
    with op.batch_alter_table("automation_runs") as batch:
        batch.drop_column("tables")
