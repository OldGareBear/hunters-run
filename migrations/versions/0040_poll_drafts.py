"""Polls: drafts the board publishes, a background note, and one vote per household.

- polls.details becomes polls.background (the same text, under the name the board uses).
- polls.published_at: None while a poll is a draft only the board sees. Polls made
  before drafts existed were published when they were made.
- poll_voters records the household that voted (User.household: "unit:<unit>", or
  "user:<id>" for someone with no unit) instead of the person. Where two people in one
  household had both voted, the earlier record is kept; the counts are left as cast.

Revision ID: 0040
Revises: 0039
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0040"
down_revision: str | Sequence[str] | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# User.household, in SQL: the unit with its spaces squeezed and lower-cased, else the id.
HOUSEHOLD = """
    CASE WHEN btrim(u.unit) <> ''
         THEN 'unit:' || lower(regexp_replace(btrim(u.unit), '\\s+', ' ', 'g'))
         ELSE 'user:' || u.id END
"""


def upgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    op.alter_column("polls", "details", new_column_name="background")
    op.add_column("polls", sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE polls SET published_at = created_at")

    op.add_column("poll_voters", sa.Column("household", sa.String(100), nullable=True))
    if postgres:
        op.execute(
            # HOUSEHOLD is the constant above, not input.
            f"UPDATE poll_voters v SET household = {HOUSEHOLD} FROM users u WHERE u.id = v.user_id"  # noqa: S608
        )
        op.execute(
            "DELETE FROM poll_voters a USING poll_voters b "
            "WHERE a.poll_id = b.poll_id AND a.household = b.household AND a.id > b.id"
        )
    else:
        op.execute("UPDATE poll_voters SET household = 'user:' || user_id")
    with op.batch_alter_table("poll_voters") as table:
        table.alter_column("household", existing_type=sa.String(100), nullable=False)
        table.drop_column("user_id")  # its unique constraint and index go with it
        table.create_unique_constraint("uq_poll_voters_household", ["poll_id", "household"])


def downgrade() -> None:
    with op.batch_alter_table("poll_voters") as table:
        table.drop_constraint("uq_poll_voters_household", type_="unique")
        table.drop_column("household")
        table.add_column(
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=True,
                index=True,
            )
        )
    op.drop_column("polls", "published_at")
    op.alter_column("polls", "background", new_column_name="details")
