"""Communities: every row belongs to one HOA, and Postgres keeps them apart.

Adds the communities table with the first community (id 1), gives every other table a
community_id (existing rows go to community 1), makes the per-HOA unique values unique
per community, and on Postgres turns on row-level security so a transaction only sees
the community it set in app.community_id (see app/tenancy.py).

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "users",
    "invites",
    "password_resets",
    "user_sessions",
    "login_attempts",
    "documents",
    "sync_state",
    "document_access",
    "document_chunks",
    "conversations",
    "chat_messages",
    "chat_usage",
    "email_blasts",
    "email_messages",
    "reservations",
    "duties",
    "duty_reminders",
    "weekly_reviews",
    "inbound_emails",
    "audit_log",
)

# Unique per HOA from now on: (table, column, the constraint's old name on Postgres).
PER_COMMUNITY = (
    ("documents", "source_id", "uq_documents_source_id"),
    ("weekly_reviews", "week_start", "weekly_reviews_week_start_key"),
    ("inbound_emails", "message_id", "inbound_emails_message_id_key"),
)

# On SQLite, unnamed constraints need names before batch mode can drop them.
NAMES = {
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "pk": "pk_%(table_name)s",
}

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def _pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        "communities",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=63), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )
    op.execute(
        "INSERT INTO communities (id, slug, name, created_at) "
        "VALUES (1, 'default', '', CURRENT_TIMESTAMP)"
    )
    if _pg():
        op.execute("SELECT setval(pg_get_serial_sequence('communities', 'id'), 1)")

    for table in TABLES:
        with op.batch_alter_table(table, naming_convention=NAMES) as batch:
            batch.add_column(
                sa.Column("community_id", sa.Integer(), nullable=False, server_default="1")
            )
        with op.batch_alter_table(table, naming_convention=NAMES) as batch:
            batch.alter_column("community_id", server_default=None)
            batch.create_foreign_key(
                f"fk_{table}_community_id",
                "communities",
                ["community_id"],
                ["id"],
                ondelete="CASCADE",
            )
            if table != "sync_state":
                batch.create_index(f"ix_{table}_community_id", ["community_id"])

    with op.batch_alter_table("users", naming_convention=NAMES) as batch:
        batch.drop_index("ix_users_email")
        batch.create_index("ix_users_email", ["email"])
        batch.create_unique_constraint("uq_users_community_email", ["community_id", "email"])
    for table, column, pg_name in PER_COMMUNITY:
        with op.batch_alter_table(table, naming_convention=NAMES) as batch:
            batch.drop_constraint(pg_name if _pg() else f"uq_{table}_{column}", type_="unique")
            batch.create_unique_constraint(
                f"uq_{table}_community_{column}", ["community_id", column]
            )
    with op.batch_alter_table("sync_state", naming_convention=NAMES) as batch:
        batch.drop_constraint("sync_state_pkey" if _pg() else "pk_sync_state", type_="primary")
        batch.create_primary_key("sync_state_pkey", ["community_id", "source"])

    if _pg():
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY community_isolation ON {table} "
                f"USING ({POLICY}) WITH CHECK ({POLICY})"
            )


def downgrade() -> None:
    if _pg():
        for table in TABLES:
            op.execute(f"DROP POLICY IF EXISTS community_isolation ON {table}")
            op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")

    with op.batch_alter_table("sync_state", naming_convention=NAMES) as batch:
        batch.drop_constraint("sync_state_pkey", type_="primary")
        batch.create_primary_key("sync_state_pkey", ["source"])
    for table, column, pg_name in PER_COMMUNITY:
        with op.batch_alter_table(table, naming_convention=NAMES) as batch:
            batch.drop_constraint(f"uq_{table}_community_{column}", type_="unique")
            batch.create_unique_constraint(pg_name, [column])
    with op.batch_alter_table("users", naming_convention=NAMES) as batch:
        batch.drop_constraint("uq_users_community_email", type_="unique")
        batch.drop_index("ix_users_email")
        batch.create_index("ix_users_email", ["email"], unique=True)

    for table in TABLES:
        with op.batch_alter_table(table, naming_convention=NAMES) as batch:
            if table != "sync_state":
                batch.drop_index(f"ix_{table}_community_id")
            batch.drop_constraint(f"fk_{table}_community_id", type_="foreignkey")
            batch.drop_column("community_id")
    op.drop_table("communities")
