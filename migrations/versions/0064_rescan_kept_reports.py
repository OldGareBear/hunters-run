"""Messages the inbox read kept but the finance review passed over because their sender
isn't on the People page (a manager writing back to the treasurer) are looked at again,
now that the read's word counts for them.

Revision ID: 0064
Revises: 0063
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0064"
down_revision: str | Sequence[str] | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM finance_scans WHERE outcome = 'not from the board or management'")


def downgrade() -> None:
    pass  # the rows only stopped messages being looked at again
