"""Read use cases for amenity reservations: which amenities there are, when one is free
to book on a day, and the bookings a person's household has coming up.

What counts as free comes from the same week grid the booking pages draw, so the
notice, book-ahead and closing rules can't differ between clients. Times are aware
datetimes in the community's time zone.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from app.amenities import AmenityGroup
from app.config import get_settings
from app.models import Reservation
from app.permissions import Perm, has_perm
from app.services import reservations as svc
from app.usecases.base import Actor, NotAllowed, NotFound, UseCaseError


@dataclass(frozen=True)
class Space:
    slug: str
    name: str


@dataclass(frozen=True)
class AmenityView:
    key: str
    name: str
    description: str
    spaces: tuple[Space, ...]
    booking_minutes: tuple[int, ...]  # the lengths a booking may be
    needs_approval: bool
    rules: tuple[str, ...]  # the rules in plain sentences
    notes: tuple[str, ...]

    @classmethod
    def of(cls, group: AmenityGroup) -> AmenityView:
        return cls(
            key=group.key,
            name=group.label,
            description=group.description,
            spaces=tuple(Space(slug, name) for slug, name in group.spaces.items()),
            booking_minutes=tuple(group.durations()),
            needs_approval=group.rules.requires_approval,
            rules=tuple(svc.rule_summary(group)),
            notes=tuple(group.notes),
        )


@dataclass(frozen=True)
class Window:
    """A stretch of free time: a booking may start anywhere in it on a slot boundary."""

    start: datetime
    end: datetime


@dataclass(frozen=True)
class OpenTimes:
    space: Space
    day: date
    timezone: str
    slot_minutes: int
    windows: tuple[Window, ...]


@dataclass(frozen=True)
class Booking:
    id: int
    amenity: str
    space: Space
    start: datetime
    end: datetime
    status: str  # confirmed | pending
    purpose: str

    @classmethod
    def of(cls, r: Reservation) -> Booking:
        return cls(
            id=r.id,
            amenity=r.amenity_group,
            space=Space(r.space, svc.space_name(r)),
            start=svc.local(r.start),
            end=svc.local(r.end),
            status=r.status,
            purpose=r.purpose or "",
        )


def _may_use(actor: Actor) -> None:
    user = actor.user
    if not (has_perm(user, Perm.RESERVATIONS_BOOK) or has_perm(user, Perm.RESERVATIONS_MANAGE)):
        raise NotAllowed("You don't have permission to use reservations.")


def amenities(db: Session, actor: Actor) -> tuple[AmenityView, ...]:
    """The amenities taking bookings, with their rules."""
    _may_use(actor)
    return tuple(AmenityView.of(g) for g in svc.groups() if g.enabled)


def open_times(
    db: Session, actor: Actor, space: str, day: date, *, now: datetime | None = None
) -> OpenTimes:
    """When `space` is free to book on `day`, for this person: past times, times inside
    the notice period and days beyond the book-ahead limit are not free."""
    _may_use(actor)
    found = svc.find_space(space)
    if found is None:
        raise NotFound("That amenity doesn't exist.")
    group, name = found
    if not group.enabled:
        raise UseCaseError(f"The {group.label.lower()} isn't taking bookings right now.")
    week = svc.week_view(db, space, day, actor.user, now=now)
    column = (day - week.start).days
    slot = timedelta(minutes=group.rules.slot_minutes)
    first = svc.at(day, group.open_time)
    windows: list[Window] = []
    for i, row in enumerate(week.rows):
        if row[column].state != "free":
            continue
        start = first + i * slot
        if windows and windows[-1].end == start:
            windows[-1] = Window(windows[-1].start, start + slot)
        else:
            windows.append(Window(start, start + slot))
    return OpenTimes(
        space=Space(space, name),
        day=day,
        timezone=get_settings().hoa_timezone,
        slot_minutes=group.rules.slot_minutes,
        windows=tuple(windows),
    )


def mine(db: Session, actor: Actor, *, now: datetime | None = None) -> tuple[Booking, ...]:
    """The household's bookings and requests that haven't ended, soonest first."""
    actor.require(Perm.RESERVATIONS_BOOK)
    return tuple(Booking.of(r) for r in svc.upcoming_for(db, actor.user, now))
