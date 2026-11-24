"""Board offices: each community's own list (its bylaws decide), and who holds each.

A duty can be assigned to an office ("office:treasurer"), so it goes to whoever is
Treasurer this year. An office can have several holders, like three ARB members, or
none for a while; a duty for an empty office goes to the whole board.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BoardOffice, Duty, User
from app.permissions import Role

PREFIX = "office:"
MAX_OFFICES = 30
DEFAULT_OFFICES = (
    ("president", "President"),
    ("vice-president", "Vice President"),
    ("secretary", "Secretary"),
    ("treasurer", "Treasurer"),
    ("arb-member", "ARB member"),
)
# Who can hold an office: the board, and admins (who are usually on it).
HOLDER_ROLES = (Role.BOARD.value, Role.ADMIN.value)
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")


class OfficeError(ValueError):
    pass


def offices(db: Session) -> list[BoardOffice]:
    """The community's offices in order. A community that has none yet gets the usual
    five (a community always has at least one: the last can't be removed)."""
    rows = list(db.scalars(select(BoardOffice).order_by(BoardOffice.position, BoardOffice.id)))
    if rows:
        return rows
    rows = [BoardOffice(key=k, name=n, position=i) for i, (k, n) in enumerate(DEFAULT_OFFICES)]
    db.add_all(rows)
    db.flush()
    return rows


def owner_value(office: BoardOffice) -> str:
    return PREFIX + office.key


def labels(db: Session) -> dict[str, str]:
    """{"office:treasurer": "Treasurer", ...}, for showing a duty's owners."""
    return {owner_value(o): o.name for o in offices(db)}


def clean_name(name: str) -> str:
    name = " ".join((name or "").split())[:100]
    if not name:
        raise OfficeError("Give the office a name.")
    return name


def _key(db: Session, name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50] or "office"
    taken = set(db.scalars(select(BoardOffice.key)))
    key, n = base, 2
    while key in taken:
        key, n = f"{base}-{n}", n + 1
    return key


def add(db: Session, name: str) -> BoardOffice:
    rows = offices(db)
    name = clean_name(name)
    if any(o.name.lower() == name.lower() for o in rows):
        raise OfficeError(f"There's already an office called {name}.")
    if len(rows) >= MAX_OFFICES:
        raise OfficeError(f"A community can have up to {MAX_OFFICES} offices.")
    office = BoardOffice(key=_key(db, name), name=name, position=len(rows))
    db.add(office)
    db.flush()
    return office


def rename(db: Session, office: BoardOffice, name: str) -> None:
    name = clean_name(name)
    if any(o.id != office.id and o.name.lower() == name.lower() for o in offices(db)):
        raise OfficeError(f"There's already an office called {name}.")
    office.name = name


def remove(db: Session, office: BoardOffice) -> list[Duty]:
    """Removes the office from everyone who held it. Duties assigned to it go back to the
    board; they're returned so the caller can say which."""
    if len(offices(db)) <= 1:
        raise OfficeError("A community needs at least one office.")
    value = owner_value(office)
    for user in db.scalars(select(User)):
        if office.key in (user.offices or []):
            user.offices = [k for k in user.offices if k != office.key]
    changed = []
    for duty in db.scalars(select(Duty)):
        if value in (duty.owners or []):
            rest = [o for o in duty.owners if o != value]
            duty.owners = rest or [Role.BOARD.value]
            changed.append(duty)
    db.delete(office)
    db.flush()
    return changed


def holders(db: Session) -> list[User]:
    """Everyone who can hold an office: active board members and admins."""
    return list(
        db.scalars(
            select(User)
            .where(User.is_active.is_(True), User.role.in_(HOLDER_ROLES))
            .order_by(User.full_name, User.email)
        )
    )


def set_holders(db: Session, office: BoardOffice, user_ids: set[int]) -> tuple[list, list]:
    """Who holds the office now: exactly these people (board members and admins only).
    Returns (added, removed) users."""
    allowed = {u.id: u for u in holders(db)}
    if user_ids - set(allowed):
        raise OfficeError("Only active board members and administrators can hold an office.")
    added, removed = [], []
    for user in db.scalars(select(User)):
        has = office.key in (user.offices or [])
        if user.id in user_ids and not has:
            user.offices = [*(user.offices or []), office.key]
            added.append(user)
        elif user.id not in user_ids and has:
            user.offices = [k for k in user.offices if k != office.key]
            removed.append(user)
    return added, removed


def names_of(db: Session, user: User) -> list[str]:
    """The names of the offices a person holds, in the community's order."""
    held = set(user.offices or [])
    return [o.name for o in offices(db) if o.key in held]
