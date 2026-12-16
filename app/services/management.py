"""Who management is: the people with the Management role on the People page.

The management company is on the portal the way everyone else is. Someone invites the
property manager (and anyone else at the firm who should hear from the community) with
the Management role; they accept the invite and sign in like any other member. A firm can
have as many people in the role as it likes, and a firm's shared office inbox can be
invited as one of them.

Everything the portal sends to management goes to the active people with that role, and
only to them: Ask management, the management copy of the weekly email, automations that
forward or email management, form submissions and booking requests that go to
management. There is no address for management in the settings.

With nobody in the role, nothing goes to management, and the pages that would send to
management say so (NONE_YET), so nobody thinks a message went that didn't.

Who is in the role is the only thing decided here; what management may see is the role's
permissions (app/permissions.py), the same for every member of the role.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User
from app.permissions import Role

NONE_YET = "Nobody has the Management role on the People page yet, so nothing goes to management."
# What a page adds for someone who may invite people (see Perm.USERS_INVITE_ANY).
HOW_TO_ADD = "Invite the property manager on the People page with the Management role."


def people(db: Session) -> list[User]:
    """The active people with the Management role, in the order they joined."""
    return list(
        db.scalars(
            select(User)
            .where(User.is_active.is_(True), User.role == Role.MANAGEMENT.value)
            .order_by(User.id)
        )
    )


def addresses(db: Session) -> list[str]:
    """Their email addresses, lowercased and sorted: who an email to management goes to."""
    return sorted({u.email.strip().lower() for u in people(db) if u.email.strip()})


def address_set(db: Session) -> set[str]:
    return set(addresses(db))


def on_portal(db: Session) -> bool:
    """Whether anyone would get an email sent to management."""
    return bool(addresses(db))


@dataclass(frozen=True)
class Reach:
    """Who an email to management would reach right now, for a page to say plainly."""

    people: tuple[str, ...]  # "Name (email)", one per person

    @property
    def nobody(self) -> bool:
        return not self.people

    @property
    def words(self) -> str:
        if self.nobody:
            return NONE_YET
        return "Email to management goes to " + _joined(self.people) + "."


def _joined(items: tuple[str, ...]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def reach(db: Session) -> Reach:
    out = []
    for u in people(db):
        name = (u.full_name or "").strip()
        out.append(f"{name} ({u.email})" if name else u.email)
    return Reach(tuple(out))
