"""Read use case for the duty calendar: what's overdue and what's coming due.

The duty calendar is the board's and management's working list, so reading it takes the
same permission as managing it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from app.permissions import Perm
from app.services import duties as svc
from app.usecases.base import Actor, UseCaseError

MAX_DAYS = 366


@dataclass(frozen=True)
class DutyDue:
    duty_id: int
    title: str
    details: str
    due: date
    overdue: bool
    hard_deadline: bool  # a legal or contract date, not a target
    owners: tuple[str, ...]  # who it's assigned to, as names or groups


def upcoming(
    db: Session, actor: Actor, *, days: int = 30, today: date | None = None
) -> tuple[DutyDue, ...]:
    """Overdue duties, then the ones due in the next `days` days, none marked done."""
    actor.require(Perm.DUTIES_MANAGE)
    if not 1 <= days <= MAX_DAYS:
        raise UseCaseError(f"Choose between 1 and {MAX_DAYS} days.")
    names = svc.assignee_choices(db).names()
    return tuple(
        DutyDue(
            duty_id=u.duty.id,
            title=u.duty.title,
            details=u.duty.details or "",
            due=u.due,
            overdue=u.overdue,
            hard_deadline=u.duty.hard_deadline,
            owners=tuple(svc.owner_label(o, names) for o in u.duty.owners or []),
        )
        for u in svc.upcoming(db, today or svc.local_today(), days=days)
    )
