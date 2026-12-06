"""Read use case for the community calendar: the events coming up, one entry per date.

Times are the community's local wall-clock times (`timezone` names the zone), because
that is how a meeting is announced and how a person plans around it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time

from sqlalchemy.orm import Session

from app.config import get_settings
from app.services import events as svc
from app.usecases.base import Actor, UseCaseError

MAX_DAYS = 366


@dataclass(frozen=True)
class EventDate:
    event_id: int
    title: str
    kind: str
    day: date
    start_time: time
    end_time: time | None
    timezone: str
    location: str
    online_link: str
    details: str
    repeats: str  # "Every month on the first Monday", or "" for a one-off


def upcoming(
    db: Session, actor: Actor, *, days: int = 90, today: date | None = None
) -> tuple[EventDate, ...]:
    """Every event date from today through `days` days ahead, soonest first. Anyone
    signed in to the community may see its calendar."""
    if not 1 <= days <= MAX_DAYS:
        raise UseCaseError(f"Choose between 1 and {MAX_DAYS} days.")
    zone = get_settings().hoa_timezone
    out = []
    for u in svc.upcoming(db, today or svc.local_today(), days=days):
        e = u.event
        out.append(
            EventDate(
                event_id=e.id,
                title=e.title,
                kind=e.kind,
                day=u.day,
                start_time=e.start_time,
                end_time=e.end_time,
                timezone=zone,
                location=e.location or "",
                online_link=e.online_link or "",
                details=e.details or "",
                repeats="" if e.repeat == "none" else svc.repeat_label(e),
            )
        )
    return tuple(out)
