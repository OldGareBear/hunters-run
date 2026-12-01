"""Steps of a duty: the dated parts of a job, worked back from its deadline.

A board's yearly jobs come in chains. The budget is drafted by Oct 1, sent to owners as a
draft by Nov 1 and as final by Dec 1; the annual meeting is scheduled, its notice sent,
then held. Each part is a duty of its own (it comes due, is marked done, can be overdue),
and a step is a duty that is dated from another duty, its parent: `offset_days` before
the parent's deadline (a negative offset is after it). Move the parent's date and every
step moves with it.

A step keeps its own `first_due` and `repeat`, copied from its parent and its offset, so
everything that reads a schedule (the Duties page, the weekly review, Mark done) treats a
step like any other duty. This module keeps those copies right; there is one level only:
a parent isn't a step, and a step has no steps.

These are plain rules on the business objects: no web request, no commit. The use cases
in app/usecases/duty_steps.py check who may do what, record it and commit.
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Duty
from app.services import duties as duty_service
from app.services.duties import REPEATS, DutyError, _add_months, occurrences, start_tracking

# A step falls within a year of its parent's deadline, either way.
MAX_OFFSET_DAYS = 365


def offset_label(days: int | None) -> str:
    """How a step's place reads on a page: "30 days before", "On the deadline"."""
    if not days:
        return "On the deadline"
    n = abs(days)
    unit = "day" if n == 1 else "days"
    return f"{n} {unit} {'before' if days > 0 else 'after'}"


def nearest_offset(parent: Duty, day: date) -> int:
    """Days from `day` to the parent's nearest deadline: positive when `day` is before it.

    For a yearly parent due Dec 1, Nov 1 is 30 days before whatever year it's in; for a
    one-time parent it's simply the days between the two dates."""
    window = timedelta(days=MAX_OFFSET_DAYS + 31)
    unit, every = REPEATS.get(parent.repeat, ("months", 0))
    anchor = parent
    if every and day - window < parent.first_due:
        # A repeating deadline also falls in the years before its first due date, so a
        # duty uploaded with last year's dates still finds its place.
        if unit == "weeks":
            back = parent.first_due - timedelta(weeks=every * 60)
        else:
            back = _add_months(parent.first_due, -120)
        anchor = SimpleNamespace(first_due=back, repeat=parent.repeat)
    dates = list(occurrences(anchor, day - window, day + window)) or [parent.first_due]
    deadline = min(dates, key=lambda d: (abs((d - day).days), d))
    return (deadline - day).days


def check_offset(days: int) -> int:
    if abs(days) > MAX_OFFSET_DAYS:
        raise DutyError("A step has to fall within a year of the deadline.")
    return days


def _schedule(step: Duty, first_due: date, repeat: str, today: date) -> None:
    changed = (step.first_due, step.repeat) != (first_due, repeat)
    step.first_due, step.repeat = first_due, repeat
    if changed or step.tracked_from is None:
        start_tracking(step, today)


def place(step: Duty, parent: Duty, offset_days: int, today: date | None = None) -> None:
    """Make `step` a step of `parent`, `offset_days` before its deadline."""
    if parent.parent_id is not None:
        raise DutyError(f'"{parent.title}" is itself a step, so it can\'t have steps.')
    if step.id is not None and step.id == parent.id:
        raise DutyError("A duty can't be a step of itself.")
    if step.steps:
        raise DutyError(f'"{step.title}" has steps of its own, so it can\'t be a step.')
    if parent.repeat not in REPEATS:
        raise DutyError(f'"{parent.title}" has a schedule a step can\'t follow.')
    check_offset(offset_days)
    step.parent = parent
    step.offset_days = offset_days
    _schedule(step, parent.first_due - timedelta(days=offset_days), parent.repeat,
              today or duty_service.local_today())  # fmt: skip


def follow(parent: Duty, today: date | None = None) -> None:
    """After the parent's schedule changed: move each step with it."""
    for step in parent.steps:
        days = step.offset_days or 0
        _schedule(step, parent.first_due - timedelta(days=days), parent.repeat,
                  today or duty_service.local_today())  # fmt: skip


def moved(step: Duty) -> None:
    """After someone changed a step's own date: keep it a step, at its new distance from
    the deadline, and on its parent's repeat."""
    parent = step.parent
    if parent is None:
        return
    step.offset_days = check_offset(nearest_offset(parent, step.first_due))
    step.repeat = parent.repeat


def unlink(step: Duty) -> None:
    """Make a step a duty of its own again, keeping its dates."""
    step.parent = None
    step.offset_days = None


def linkable(db: Session, parent: Duty) -> list[Duty]:
    """Duties that could become steps of `parent`: not it, not already a step, no steps."""
    rows = db.scalars(select(Duty).where(Duty.parent_id.is_(None), Duty.id != parent.id))
    return sorted((d for d in rows if not d.steps), key=lambda d: d.title.lower())


def ordered_steps(parent: Duty) -> list[Duty]:
    """The parent's steps in the order they come due, earliest first."""
    return sorted(parent.steps, key=lambda s: (-(s.offset_days or 0), s.title.lower()))
