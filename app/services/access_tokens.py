"""Personal access tokens: making one, checking one a program presents, and revoking one.

A token stands for its owner in one community. It carries no permissions of its own: a
program using it may do what the owner's role allows right now, so a person whose role
changes or who is deactivated takes their tokens' reach with them. Only a SHA-256 hash
is stored, and the community scoping in app/tenancy.py means a token made in one
community is unknown in every other.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import AccessToken, User, as_utc
from app.security.tokens import hash_token, new_token

# A fixed prefix lets secret scanners (and people) recognise a leaked token.
PREFIX = "hoa_pat_"
LIFETIMES = (30, 90, 365)  # days a person may choose
MAX_ACTIVE = 10
SCOPES = ("read",)  # what a token may be used for; writes come with OAuth consent
TOUCH_EVERY = timedelta(minutes=5)


def issue(
    db: Session, user: User, name: str, days: int, scope: str = "read"
) -> tuple[AccessToken, str]:
    """A new token row and the token itself, which is never stored and can't be shown
    again."""
    raw = PREFIX + new_token()
    row = AccessToken(
        user_id=user.id,
        name=name,
        token_hash=hash_token(raw),
        prefix=raw[: len(PREFIX) + 4],
        scope=scope,
        expires_at=utcnow() + timedelta(days=days),
    )
    db.add(row)
    db.flush()
    return row, raw


def active_for(db: Session, user: User) -> list[AccessToken]:
    """The person's tokens that still work, newest first."""
    q = select(AccessToken).where(
        AccessToken.user_id == user.id,
        AccessToken.revoked_at.is_(None),
        AccessToken.expires_at > utcnow(),
    )
    return list(db.scalars(q.order_by(AccessToken.created_at.desc(), AccessToken.id.desc())))


def count_active(db: Session, user: User) -> int:
    q = select(func.count(AccessToken.id)).where(
        AccessToken.user_id == user.id,
        AccessToken.revoked_at.is_(None),
        AccessToken.expires_at > utcnow(),
    )
    return db.scalar(q) or 0


def authenticate(db: Session, raw: str) -> AccessToken | None:
    """The token row for `raw` if it still works for an active person, else None. Notes
    when it was last used (at most every few minutes, to spare the database)."""
    if not raw.startswith(PREFIX):
        return None
    row = db.scalar(select(AccessToken).where(AccessToken.token_hash == hash_token(raw)))
    now = utcnow()
    if (
        row is None
        or row.revoked_at is not None
        or as_utc(row.expires_at) <= now
        or not row.user.is_active
    ):
        return None
    if row.last_used_at is None or now - as_utc(row.last_used_at) > TOUCH_EVERY:
        row.last_used_at = now
        db.commit()
    return row


def revoke(row: AccessToken) -> None:
    if row.revoked_at is None:
        row.revoked_at = utcnow()
