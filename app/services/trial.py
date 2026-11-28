"""A new HOA's free first month, with no card asked for.

An HOA that signs up gets TRIAL_DAYS free (30 unless set; 0 turns the free month off).
Nothing is ever locked when the month ends: until payments are open (Stripe, DEPLOY.md
step 17), its administrators can only say they'd like to keep the portal, and that
emails the people who run this deployment (SIGNUP_NOTIFY_EMAILS), who take it from
there. Once payments are open, the same button starts the monthly plan on Stripe's page.

A week before the month ends, the worker emails the HOA's administrators once. When it
ends, it emails the people who run this deployment once, saying whether the HOA asked
to keep it. HOAs that didn't sign up here (the first community) have no free month.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import base_settings, get_settings
from app.db import utcnow
from app.email.outbox import enqueue
from app.models import CommunityBilling, User, as_utc
from app.permissions import Role
from app.services import billing

REMIND_DAYS = 7  # the administrators' reminder goes this long before the end


@dataclass(frozen=True)
class Trial:
    ends_at: datetime
    days_left: int  # whole days, rounded up; 0 once it has ended
    asked_at: datetime | None  # when an administrator said they'd like to keep it
    paid: bool

    @property
    def ended(self) -> bool:
        return self.days_left == 0

    @property
    def ending_soon(self) -> bool:
        return self.days_left <= REMIND_DAYS

    @property
    def end_words(self) -> str:
        d = self.ends_at
        return f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}"


def days() -> int:
    return max(0, base_settings().trial_days)


def start(db: Session, now: datetime | None = None) -> datetime | None:
    """Start the free month for the community in scope. Returns when it ends."""
    n = days()
    if not n:
        return None
    row = billing.account(db) or CommunityBilling(status="")
    row.trial_ends_at = (now or utcnow()) + timedelta(days=n)
    db.add(row)
    db.flush()
    return row.trial_ends_at


def state(db: Session, now: datetime | None = None) -> Trial | None:
    row = billing.account(db)
    if row is None or row.trial_ends_at is None:
        return None
    ends = as_utc(row.trial_ends_at)
    left = max(0, math.ceil((ends - (now or utcnow())).total_seconds() / 86400))
    return Trial(ends, left, row.keep_asked_at, row.status in billing.PAID)


def _notify_to() -> str:
    return base_settings().signup_notify_emails.strip()


def can_ask() -> bool:
    """Whether the keep button has someone to tell (or Stripe to send them to)."""
    return billing.offered(billing.PLAN) or bool(_notify_to())


def ask_to_keep(db: Session, user: User) -> bool:
    """An administrator would like to keep the portal: tell the people who run this
    deployment, once. False when there's no one to tell."""
    row = billing.account(db)
    if row is None or row.trial_ends_at is None:
        return False
    if row.keep_asked_at is not None:
        return True
    to = _notify_to()
    if not to:
        return False
    row.keep_asked_at = utcnow()
    trial = state(db)
    s = get_settings()
    enqueue(
        db,
        to=to,
        reply_to=user.email,
        subject=f"{s.hoa_name} would like to keep its portal",
        template="trial_keep",
        kind="trial_keep",
        who=user,
        trial=trial,
    )
    db.flush()
    return True


def _admins(db: Session) -> list[User]:
    return list(
        db.scalars(select(User).where(User.role == Role.ADMIN.value, User.is_active.is_(True)))
    )


def remind_due(db: Session, now: datetime | None = None) -> str:
    """The worker's check: the administrators' reminder, then the end notice, each once."""
    row = billing.account(db)
    trial = state(db, now)
    if row is None or trial is None or trial.paid:
        return ""
    done = ""
    if trial.ending_soon and row.trial_reminded_at is None and row.keep_asked_at is None:
        row.trial_reminded_at = utcnow()
        for admin in _admins(db):
            enqueue(
                db,
                to=admin.email,
                reply_to=_notify_to(),
                subject=f"Your free month ends {trial.end_words}",
                template="trial_reminder",
                kind="trial_reminder",
                name=admin.full_name.split(" ")[0] if admin.full_name else "",
                trial=trial,
                stripe=billing.offered(billing.PLAN),
                can_reply=bool(_notify_to()),
            )
        done = "reminded"
    if trial.ended and row.trial_end_noticed_at is None:
        row.trial_end_noticed_at = utcnow()
        to = _notify_to()
        if to:
            s = get_settings()
            enqueue(
                db,
                to=to,
                subject=f"{s.hoa_name}'s free month ended",
                template="trial_ended",
                kind="trial_ended",
                trial=trial,
            )
        done = "ended"
    if done:
        db.commit()
    return done
