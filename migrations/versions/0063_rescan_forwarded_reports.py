"""Messages the finance review passed over because their sender didn't check out by the
message's own headers are looked at again, now that forwarded mail is checked by its ARC
chain and the inbox read's word counts.

Revision ID: 0063
Revises: 0062
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0063"
down_revision: str | Sequence[str] | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM finance_scans WHERE outcome = 'not from the board or management'")


def downgrade() -> None:
    pass  # the rows only stopped messages being looked at again
