"""A report is kept per occurrence its automation ran for, so a run again for the same
month refreshes the one report. Reports made before for one occurrence point at the newest
(replaced_by_id), the newest takes the occurrence as its period, and a publish todo made
for an older one moves to the newest.

Revision ID: 0065
Revises: 0064
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0065"
down_revision: str | Sequence[str] | None = "0064"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.add_column(sa.Column("replaced_by_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_reports_replaced_by", "reports", ["replaced_by_id"], ["id"], ondelete="SET NULL"
        )
    if context.is_offline_mode():  # offline (--sql) can't read the reports
        return
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, automation_id, title, publish_duty_id FROM reports ORDER BY id")
    ).fetchall()
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault((r.automation_id, r.title), []).append(r)
    for (_, title), reports in groups.items():
        newest = reports[-1]
        occurrence = title.split(": ", 1)[1] if ": " in title else ""
        if occurrence:
            bind.execute(
                sa.text("UPDATE reports SET period = :p WHERE id = :id"),
                {"p": f"for:{occurrence}"[:500], "id": newest.id},
            )
        duty_id = newest.publish_duty_id
        for old in reports[:-1]:
            bind.execute(
                sa.text("UPDATE reports SET replaced_by_id = :n WHERE id = :id"),
                {"n": newest.id, "id": old.id},
            )
            if duty_id is None and old.publish_duty_id is not None:
                duty_id = old.publish_duty_id
                bind.execute(
                    sa.text("UPDATE reports SET publish_duty_id = NULL WHERE id = :id"),
                    {"id": old.id},
                )
                bind.execute(
                    sa.text("UPDATE reports SET publish_duty_id = :d WHERE id = :id"),
                    {"d": duty_id, "id": newest.id},
                )
                details = bind.execute(
                    sa.text("SELECT details FROM duties WHERE id = :d"), {"d": duty_id}
                ).scalar()
                if details:
                    bind.execute(
                        sa.text("UPDATE duties SET details = :t WHERE id = :d"),
                        {"t": re.sub(rf"/reports/{old.id}\b", f"/reports/{newest.id}", details),
                         "d": duty_id},
                    )  # fmt: skip


def downgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.drop_constraint("fk_reports_replaced_by", type_="foreignkey")
        batch.drop_column("replaced_by_id")
