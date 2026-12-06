"""Who is acting: the person a client is signed in as, and what their role lets them do,
so a page, an app or a program can show only what the person may use."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.permissions import Perm, Role, has_perm
from app.usecases.base import Actor


@dataclass(frozen=True)
class Me:
    id: int
    full_name: str
    email: str
    role: str  # admin | board | management | homeowner
    role_label: str  # the role in plain words, like "Board member"
    permissions: tuple[str, ...]  # what the role lets them do, like "reservations.book"


def whoami(db: Session, actor: Actor) -> Me:
    user = actor.user
    return Me(
        id=user.id,
        full_name=user.full_name or "",
        email=user.email,
        role=user.role,
        role_label=Role(user.role).label,
        permissions=tuple(sorted(p.value for p in Perm if has_perm(user, p))),
    )
