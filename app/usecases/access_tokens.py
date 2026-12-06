"""Use cases for personal access tokens: make one, list your own, revoke one.

Anyone signed in may make tokens for themselves; a token acts with their own role, so it
grants nothing they couldn't already do. See app/services/access_tokens.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.audit import audit
from app.models import AccessToken
from app.services import access_tokens as svc
from app.usecases.base import Actor, Done, NotFound, UseCaseError


@dataclass(frozen=True)
class TokenView:
    id: int
    name: str
    prefix: str  # the token's first characters, to tell it apart
    scope: str
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None

    @classmethod
    def of(cls, row: AccessToken) -> TokenView:
        return cls(
            id=row.id,
            name=row.name,
            prefix=row.prefix,
            scope=row.scope,
            created_at=row.created_at,
            expires_at=row.expires_at,
            last_used_at=row.last_used_at,
        )


@dataclass(frozen=True)
class NewToken:
    """A token just made. `secret` is shown once and never again."""

    token: TokenView
    secret: str


def create(db: Session, actor: Actor, *, name: str, days: int) -> NewToken:
    name = " ".join(name.split())[:100]
    if not name:
        raise UseCaseError("Give the token a name, like the app you'll use it in.")
    if days not in svc.LIFETIMES:
        choices = ", ".join(str(d) for d in svc.LIFETIMES)
        raise UseCaseError(f"Choose how long it lasts: {choices} days.")
    if svc.count_active(db, actor.user) >= svc.MAX_ACTIVE:
        raise UseCaseError(
            f"You have {svc.MAX_ACTIVE} tokens already. Revoke one you no longer use first."
        )
    row, secret = svc.issue(db, actor.user, name, days)
    audit(
        db,
        "access_token.created",
        actor=actor.user,
        target_type="access_token",
        target_id=row.id,
        ip=actor.ip,
        name=name,
        days=days,
        scope=row.scope,
    )
    db.commit()
    return NewToken(TokenView.of(row), secret)


def mine(db: Session, actor: Actor) -> tuple[TokenView, ...]:
    return tuple(TokenView.of(r) for r in svc.active_for(db, actor.user))


def revoke(db: Session, actor: Actor, token_id: int) -> Done:
    row = next((r for r in svc.active_for(db, actor.user) if r.id == token_id), None)
    if row is None:
        raise NotFound("That token isn't one of yours, or it has already stopped working.")
    svc.revoke(row)
    audit(
        db,
        "access_token.revoked",
        actor=actor.user,
        target_type="access_token",
        target_id=row.id,
        ip=actor.ip,
        name=row.name,
    )
    db.commit()
    return Done(f"Revoked “{row.name}”. Anything using it is signed out.", row.id)
