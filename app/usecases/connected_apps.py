"""Use cases for the apps a person has approved through sign-in (OAuth): list them, and
disconnect one. Approving happens on the consent page; see app/services/oauth.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.audit import audit
from app.models import OAuthGrant
from app.services import oauth as svc
from app.usecases.base import Actor, Done, NotFound


@dataclass(frozen=True)
class AppView:
    id: int  # the approval's id, for disconnecting
    name: str
    scope: str
    connected_at: datetime
    last_used_at: datetime | None

    @classmethod
    def of(cls, grant: OAuthGrant) -> AppView:
        return cls(
            id=grant.id,
            name=grant.client.name,
            scope=grant.scope,
            connected_at=grant.created_at,
            last_used_at=grant.last_used_at,
        )


def mine(db: Session, actor: Actor) -> tuple[AppView, ...]:
    return tuple(AppView.of(g) for g in svc.grants_for(db, actor.user))


def disconnect(db: Session, actor: Actor, app_id: int) -> Done:
    grant = next((g for g in svc.grants_for(db, actor.user) if g.id == app_id), None)
    if grant is None:
        raise NotFound("That app isn't connected to your account.")
    svc.end_grant(db, grant)
    audit(
        db,
        "oauth.disconnected",
        actor=actor.user,
        target_type="oauth_grant",
        target_id=grant.id,
        ip=actor.ip,
        app=grant.client.name,
    )
    db.commit()
    return Done(f"Disconnected {grant.client.name}. It can't read the portal any more.", grant.id)
