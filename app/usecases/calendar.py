"""Read use case for the community calendar: the events coming up, one entry per date.

Times are the community's local wall-clock times (`timezone` names the zone), because
that is how a meeting is announced and how a person plans around it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time, timedelta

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


def _views(rows) -> tuple[EventDate, ...]:
    zone = get_settings().hoa_timezone
    return tuple(
        EventDate(
            event_id=u.event.id,
            title=u.event.title,
            kind=u.event.kind,
            day=u.day,
            start_time=u.event.start_time,
            end_time=u.event.end_time,
            timezone=zone,
            location=u.event.location or "",
            online_link=u.event.online_link or "",
            details=u.event.details or "",
            repeats="" if u.event.repeat == "none" else svc.repeat_label(u.event),
        )
        for u in rows
    )


def upcoming(
    db: Session, actor: Actor, *, days: int = 90, today: date | None = None
) -> tuple[EventDate, ...]:
    """Every event date from today through `days` days ahead, soonest first. Anyone
    signed in to the community may see its calendar."""
    if not 1 <= days <= MAX_DAYS:
        raise UseCaseError(f"Choose between 1 and {MAX_DAYS} days.")
    return _views(svc.upcoming(db, today or svc.local_today(), days=days))


def between(
    db: Session, actor: Actor, start: date | None = None, end: date | None = None
) -> tuple[EventDate, ...]:
    """Every event date from `start` to `end`, inclusive, past ones too (a date skipped
    on the calendar is left out, as on the Calendar page); by default the last 30 days and
    the next 90. Anyone signed in may see it."""
    today = svc.local_today()
    start = start or today - timedelta(days=30)
    end = end or today + timedelta(days=90)
    check_span(start, end)
    return _views(svc.between(db, start, end))


def check_span(start: date, end: date) -> None:
    if end < start:
        raise UseCaseError("The end comes before the start.")
    if end - start > timedelta(days=MAX_DAYS):
        raise UseCaseError(f"Ask for at most {MAX_DAYS} days at a time.")
