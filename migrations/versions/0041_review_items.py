"""Every weekly review item is a duty or a suggested duty, and either can be closed from
the review email.

- duty_instances.completed_by_email and .note: who marked a due date done when they did
  it from the review email without an account (a management notify address), and what
  they said about it ("Notices went out to owners in August").
- duty_suggestions.email_ids: the kept emails a suggestion rests on, so only people who may
  read them see it.
- duty_suggestions.decided_by_email and .decision_note: the same for a suggestion that was
  closed as done or rejected from the review email.

Revision ID: 0041
Revises: 0040
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0041"
down_revision: str | Sequence[str] | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "duty_instances",
        sa.Column("completed_by_email", sa.String(320), nullable=False, server_default=""),
    )
    op.add_column("duty_instances", sa.Column("note", sa.Text(), nullable=False, server_default=""))
    op.add_column(
        "duty_suggestions",
        sa.Column("email_ids", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "duty_suggestions",
        sa.Column("decided_by_email", sa.String(320), nullable=False, server_default=""),
    )
    op.add_column(
        "duty_suggestions",
        sa.Column("decision_note", sa.Text(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("duty_suggestions", "decision_note")
    op.drop_column("duty_suggestions", "decided_by_email")
    op.drop_column("duty_suggestions", "email_ids")
    op.drop_column("duty_instances", "note")
    op.drop_column("duty_instances", "completed_by_email")
