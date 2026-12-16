"""Duties and automations as one system: an automation can be tied to a duty.

A duty's head start used to be a recipe named on the duty (duties.helper_recipe, with
the board's note in helper_note). Now it's an automation tied to the duty: it uses a
skill (the same recipes, by the same keys), has a trigger saying when it starts, and a
dial saying how far it goes on its own. Each head start (one run) records which
automation made it.

This moves each duty's recipe onto an automation that does exactly what the recipe did:

- the budget: started only when a board member presses the button; its email waits for
  a board member's Send ("get it ready", to the board);
- the newsletter: starts itself on each due date, catching up a missed one for 10 days,
  and emails the duty's own board members once it's ready ("do it for us", no approvals
  left, to the duty's people).

Its earlier head starts are tied to it, so a due date already prepared isn't prepared
again. duties.helper_recipe and helper_note are left in place, unused, for one release.

Revision ID: 0049
Revises: 0048
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import context, op

revision: str = "0049"
down_revision: str | Sequence[str] | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# What each recipe did, as an automation (the skill's name, trigger, dial and audience).
# Written out here, not imported, so this migration stays as it is when the code moves.
RECIPES = {
    "budget": ("Draft next year's budget", {"on": "run_now"}, "ready", "board"),
    "newsletter": ("Write this month's newsletter", {"on": "due", "days": 0}, "do", "duty"),
}


def upgrade() -> None:
    with op.batch_alter_table("automations") as batch:
        batch.add_column(
            sa.Column(
                "duty_id",
                sa.Integer(),
                sa.ForeignKey("duties.id", ondelete="SET NULL", name="fk_automations_duty_id"),
                nullable=True,
            )
        )
        batch.add_column(sa.Column("skill", sa.String(40), nullable=False, server_default=""))
        batch.add_column(sa.Column("mode", sa.String(10), nullable=False, server_default="ready"))
        batch.create_index("ix_automations_duty_id", ["duty_id"])
    with op.batch_alter_table("head_starts") as batch:
        batch.add_column(
            sa.Column(
                "automation_id",
                sa.Integer(),
                sa.ForeignKey(
                    "automations.id", ondelete="SET NULL", name="fk_head_starts_automation_id"
                ),
                nullable=True,
            )
        )
        batch.create_index("ix_head_starts_automation_id", ["automation_id"])
    if not context.is_offline_mode():  # offline (--sql) can't read the duties to move
        move_recipes(op.get_bind())


def move_recipes(bind: sa.Connection) -> None:
    """Each duty's recipe becomes an automation tied to it, with its head starts."""
    duties = sa.table(
        "duties",
        sa.column("id", sa.Integer),
        sa.column("community_id", sa.Integer),
        sa.column("helper_recipe", sa.String),
        sa.column("helper_note", sa.Text),
    )
    automations = sa.table(
        "automations",
        sa.column("id", sa.Integer),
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
        sa.column("duty_id", sa.Integer),
        sa.column("skill", sa.String),
        sa.column("mode", sa.String),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("turned_on_at", sa.DateTime(timezone=True)),
    )
    head_starts = sa.table(
        "head_starts",
        sa.column("duty_id", sa.Integer),
        sa.column("automation_id", sa.Integer),
    )
    now = datetime.now(UTC)
    rows = bind.execute(
        sa.select(duties.c.id, duties.c.community_id, duties.c.helper_recipe, duties.c.helper_note)
        .where(duties.c.helper_recipe != "")
        .order_by(duties.c.id)
    ).all()
    for duty_id, community_id, recipe, note in rows:
        if recipe not in RECIPES:
            continue  # not a recipe the code has: it did nothing before, and does nothing now
        name, trigger, mode, audience = RECIPES[recipe]
        new_id = bind.execute(
            automations.insert()
            .values(
                community_id=community_id,
                name=name,
                wrote="",
                senders=[],
                test="",
                note_ask="",
                action="duty",
                status="on",
                builtin="",
                approvals_left=0,
                trigger="duty",
                schedule=trigger,
                reads=[],
                does=[],
                recipients=[audience],
                ask=note or "",
                duty_id=duty_id,
                skill=recipe,
                mode=mode,
                created_at=now,
                turned_on_at=now,
            )
            .returning(automations.c.id)
        ).scalar_one()
        bind.execute(
            head_starts.update()
            .where(head_starts.c.duty_id == duty_id)
            .values(automation_id=new_id)
        )


def downgrade() -> None:
    if not context.is_offline_mode():
        move_back(op.get_bind())
    with op.batch_alter_table("head_starts") as batch:
        batch.drop_index("ix_head_starts_automation_id")
        batch.drop_column("automation_id")
    with op.batch_alter_table("automations") as batch:
        batch.drop_index("ix_automations_duty_id")
        for name in ("mode", "skill", "duty_id"):
            batch.drop_column(name)


def move_back(bind: sa.Connection) -> None:
    """Each duty's automation becomes its recipe again; duty automations are deleted."""
    automations = sa.table(
        "automations",
        sa.column("id", sa.Integer),
        sa.column("trigger", sa.String),
        sa.column("status", sa.String),
        sa.column("duty_id", sa.Integer),
        sa.column("skill", sa.String),
        sa.column("ask", sa.Text),
    )
    duties = sa.table(
        "duties",
        sa.column("id", sa.Integer),
        sa.column("helper_recipe", sa.String),
        sa.column("helper_note", sa.Text),
    )
    for _id, duty_id, skill, ask in bind.execute(
        sa.select(automations.c.id, automations.c.duty_id, automations.c.skill, automations.c.ask)
        .where(automations.c.trigger == "duty", automations.c.status != "off")
        .where(automations.c.duty_id.is_not(None))
        .order_by(automations.c.id)
    ).all():
        bind.execute(
            duties.update()
            .where(duties.c.id == duty_id)
            .values(helper_recipe=skill, helper_note=ask or "")
        )
    head_starts = sa.table("head_starts", sa.column("automation_id", sa.Integer))
    bind.execute(head_starts.update().values(automation_id=None))
    bind.execute(automations.delete().where(automations.c.trigger == "duty"))
