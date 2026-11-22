"""Online forms, people's drafts and submissions, their files, and files on emails.

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("forms", "form_submissions", "form_files", "email_attachments")

POLICY = """
    community_id = nullif(current_setting('app.community_id', true), '')::integer
    OR current_setting('app.all_communities', true) = 'on'
"""


def _pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _community():
    return sa.Column(
        "community_id",
        sa.Integer(),
        sa.ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )


def _ts(name: str, nullable: bool = False):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "forms",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column("slug", sa.String(length=60), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("fields", sa.JSON(), nullable=False),
        sa.Column("recipients", sa.JSON(), nullable=False),
        sa.Column("notify_management", sa.Boolean(), nullable=False),
        sa.Column("copy_submitter", sa.Boolean(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        _ts("created_at"),
        _ts("updated_at"),
        sa.UniqueConstraint("community_id", "slug"),
    )
    op.create_table(
        "form_submissions",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column("form_id", sa.Integer(), sa.ForeignKey("forms.id"), nullable=False),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("answers", sa.JSON(), nullable=False),
        sa.Column("fields", sa.JSON(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("sent_to", sa.Text(), nullable=False),
        _ts("created_at"),
        _ts("updated_at"),
        _ts("submitted_at", nullable=True),
    )
    op.create_table(
        "form_files",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column(
            "submission_id",
            sa.Integer(),
            sa.ForeignKey("form_submissions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("field_key", sa.String(length=60), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=100), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        _ts("created_at"),
    )
    op.create_table(
        "email_attachments",
        sa.Column("id", sa.Integer(), primary_key=True),
        _community(),
        sa.Column(
            "message_id",
            sa.Integer(),
            sa.ForeignKey("email_messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=100), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
    )
    for table, cols in (
        ("forms", ["community_id"]),
        ("form_submissions", ["community_id"]),
        ("form_submissions", ["form_id"]),
        ("form_submissions", ["user_id"]),
        ("form_submissions", ["status"]),
        ("form_files", ["community_id"]),
        ("form_files", ["submission_id"]),
        ("email_attachments", ["community_id"]),
        ("email_attachments", ["message_id"]),
    ):
        op.create_index(f"ix_{table}_{cols[0]}", table, cols)
    if _pg():
        for table in TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY community_isolation ON {table} "
                f"USING ({POLICY}) WITH CHECK ({POLICY})"
            )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
