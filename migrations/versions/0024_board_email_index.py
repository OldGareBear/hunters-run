"""Board email for Hunter: threads and attachments from the inbox people cc, indexed as
documents (app/services/email_index.py).

Revision ID: 0024
Revises: 0023
"""

import hashlib
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0024"
down_revision: str | Sequence[str] | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("inbound_attachments",)

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def upgrade() -> None:
    with op.batch_alter_table("inbound_emails") as batch:
        batch.add_column(
            sa.Column("thread_key", sa.String(length=64), server_default="", nullable=False)
        )
        batch.add_column(
            sa.Column("from_staff", sa.Boolean(), server_default=sa.true(), nullable=False)
        )
        batch.add_column(sa.Column("to_cc", sa.Text(), server_default="", nullable=False))
        batch.add_column(sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_inbound_emails_thread_key", "inbound_emails", ["thread_key"])

    # Emails kept before this were read without their thread headers: each is a thread of
    # its own. They are indexed (board only) on the worker's next pass.
    bind = op.get_bind()  # migrations/env.py lets the migration see every community
    emails = sa.table("inbound_emails", sa.column("id"), sa.column("message_id"),
                      sa.column("thread_key"))  # fmt: skip
    if not context.is_offline_mode():  # printing the SQL: there are no rows to read
        for row in bind.execute(sa.select(emails.c.id, emails.c.message_id)).all():
            key = hashlib.sha256(row.message_id.strip().encode()).hexdigest()
            bind.execute(emails.update().where(emails.c.id == row.id).values(thread_key=key))

    op.create_table(
        "inbound_attachments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("community_id", sa.Integer(), nullable=False),
        sa.Column("email_id", sa.Integer(), nullable=False),
        sa.Column("filename", sa.String(length=300), nullable=False),
        sa.Column("content_type", sa.String(length=120), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("pages", sa.JSON(), nullable=False),
        sa.Column("document_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["community_id"], ["communities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["email_id"], ["inbound_emails.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_inbound_attachments_community_id", "inbound_attachments", ["community_id"])
    op.create_index("ix_inbound_attachments_email_id", "inbound_attachments", ["email_id"])
    if bind.dialect.name == "postgresql":
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY community_isolation ON {table} "
                f"USING ({POLICY}) WITH CHECK ({POLICY})"
            )


def downgrade() -> None:
    op.drop_index("ix_inbound_attachments_email_id", table_name="inbound_attachments")
    op.drop_index("ix_inbound_attachments_community_id", table_name="inbound_attachments")
    op.drop_table("inbound_attachments")
    op.drop_index("ix_inbound_emails_thread_key", table_name="inbound_emails")
    with op.batch_alter_table("inbound_emails") as batch:
        batch.drop_column("indexed_at")
        batch.drop_column("to_cc")
        batch.drop_column("from_staff")
        batch.drop_column("thread_key")
