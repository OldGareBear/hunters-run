"""Amenities move from the AMENITIES setting into each community's own rows.

Every existing community gets the amenities it had: its own AMENITIES override if it set
one, otherwise the deployment's (which defaults to app.amenities.DEFAULT_AMENITIES).
The override is then removed from communities.settings.

Revision ID: 0012
Revises: 0011
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import context, op

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("amenities",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""

RULE_KEYS = {
    "open", "close", "slot_minutes", "min_minutes", "max_minutes", "book_ahead_days",
    "min_notice_minutes", "max_upcoming", "max_per_day", "max_per_week", "gap_minutes",
    "late_cancel_minutes", "requires_approval", "ask_purpose",
}  # fmt: skip


def _pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _deployment_amenities() -> str:
    from app.config import get_settings

    return get_settings().amenities


def upgrade() -> None:
    amenities = op.create_table(
        "amenities",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=60), nullable=False),
        sa.Column("label", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("notes", sa.JSON(), nullable=False),
        sa.Column("spaces", sa.JSON(), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["community_id"], ["communities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("community_id", "key"),
    )
    op.create_index("ix_amenities_community_id", "amenities", ["community_id"])
    if not context.is_offline_mode():  # offline (--sql) can't read the rows to copy
        _copy_amenities(amenities)

    if _pg():
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY community_isolation ON {table} "
                f"USING ({POLICY}) WITH CHECK ({POLICY})"
            )


def _copy_amenities(amenities) -> None:
    bind = op.get_bind()
    communities = sa.table(
        "communities", sa.column("id", sa.Integer), sa.column("settings", sa.JSON)
    )
    now = datetime.now(UTC)
    deployment = None
    for cid, settings in bind.execute(sa.select(communities.c.id, communities.c.settings)):
        settings = dict(settings or {})
        raw = settings.pop("amenities", None)
        if raw is None:
            deployment = deployment if deployment is not None else _deployment_amenities()
            raw = deployment
        data = json.loads(raw) if isinstance(raw, str) else raw
        rows = []
        for position, (key, cfg) in enumerate((data or {}).items()):
            rows.append(
                {
                    "community_id": cid,
                    "key": key,
                    "label": str(cfg.get("label") or key),
                    "description": str(cfg.get("description", "")),
                    "notes": list(cfg.get("notes", [])),
                    "spaces": [{"slug": s, "name": n} for s, n in cfg["spaces"].items()],
                    "rules": {k: v for k, v in cfg.items() if k in RULE_KEYS},
                    "position": position,
                    "enabled": True,
                    "created_at": now,
                    "updated_at": now,
                }
            )
        if rows:
            op.bulk_insert(amenities, rows)
        bind.execute(communities.update().where(communities.c.id == cid).values(settings=settings))


def downgrade() -> None:
    # The rows aren't copied back: communities fall back to the AMENITIES setting.
    op.drop_index("ix_amenities_community_id", table_name="amenities")
    op.drop_table("amenities")
