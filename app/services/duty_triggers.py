"""When an automation tied to a duty runs: the rules, as plain functions over duties and
dates, with no database and no request.

A duty automation prepares one occurrence of its duty (one due date: the 2027 budget,
December's newsletter) and runs once for it. It starts in one of three ways:

- {"on": "due", "days": N}: N days before each due date (0 is on the day; a negative N
  is that many days after). It follows the duty's own schedule, so it moves when the
  duty's date moves, and yearly, monthly and one-time duties all work.
- {"on": "step_done", "step": duty_id}: when that duty, or a step of the same job, is
  marked done for an occurrence. The run prepares the matching occurrence of its own duty.
- {"on": "run_now"}: only when a board member presses Run now, which prepares the
  duty's next open due date (an overdue one first).

Every duty automation can also be run now. Two rules keep repeats calm:

- Catch-up, not pile-up: a start missed by up to CATCH_UP (the worker was down, or the
  automation was just added) still runs for that occurrence; older ones are skipped.
- Done means nothing to prepare: an occurrence already marked done isn't run.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models import Duty

DUE, STEP_DONE, RUN_NOW = "due", "step_done", "run_now"
KINDS = (DUE, STEP_DONE, RUN_NOW)
CATCH_UP = timedelta(days=10)
MAX_DAYS = 120  # how far before (or after) a due date a start may be set


class TriggerError(ValueError):
    """A trigger that can't run, in words for people."""


Occurrences = Callable[["Duty", date, date], Iterable[date]]


def check(raw: Mapping | None) -> dict:
    """A trigger the code can run, from a form or a stored card. Raises TriggerError."""
    raw = raw if isinstance(raw, Mapping) else {}
    on = str(raw.get("on", "")).strip()
    if on == RUN_NOW:
        return {"on": RUN_NOW}
    if on == DUE:
        try:
            days = int(raw.get("days", 0))
        except (TypeError, ValueError):
            raise TriggerError("Say how many days before the due date it should start.") from None
        if abs(days) > MAX_DAYS:
            raise TriggerError(f"It can start at most {MAX_DAYS} days before or after.")
        return {"on": DUE, "days": days}
    if on == STEP_DONE:
        try:
            step = int(raw.get("step"))
        except (TypeError, ValueError):
            raise TriggerError("Choose which step being marked done starts it.") from None
        return {"on": STEP_DONE, "step": step}
    raise TriggerError("Choose when Hunter should start it.")


def same_job(a: Duty, b: Duty) -> bool:
    """Whether two duties are one job: the same duty, a duty and its step, or two steps
    of one duty."""
    return (a.parent_id or a.id) == (b.parent_id or b.id)


def to_job(duty: Duty, due: date) -> date:
    """The job's deadline for this due date of the duty (a step is dated offset_days
    before its duty's deadline)."""
    return due + timedelta(days=duty.offset_days or 0) if duty.is_step else due


def from_job(duty: Duty, deadline: date) -> date:
    """This duty's due date for the job's deadline."""
    return deadline - timedelta(days=duty.offset_days or 0) if duty.is_step else deadline


def starts_on(trigger: Mapping, due: date) -> date | None:
    """The day a "due" trigger starts the run for an occurrence; None for the others."""
    if trigger.get("on") != DUE:
        return None
    return due - timedelta(days=int(trigger.get("days", 0)))


def due_on(
    trigger: Mapping,
    duty: Duty,
    today: date,
    done: Mapping[date, object],
    occurrences: Occurrences,
) -> date | None:
    """For the worker: the occurrence a "due" trigger starts today, if any. The latest one
    whose start day has come within CATCH_UP, unless it's marked done."""
    if trigger.get("on") != DUE:
        return None
    days = int(trigger.get("days", 0))
    # Due dates whose start day (due - days) is in [today - CATCH_UP, today].
    came = list(occurrences(duty, today - CATCH_UP + timedelta(days=days),
                            today + timedelta(days=days)))  # fmt: skip
    if not came or came[-1] in done:
        return None
    return came[-1]


def after_marked(trigger: Mapping, duty: Duty, marked: Duty, marked_due: date) -> date | None:
    """For a "step_done" trigger: the occurrence of `duty` to prepare when `marked` was
    marked done for `marked_due`, or None when this trigger doesn't watch that duty."""
    if trigger.get("on") != STEP_DONE or trigger.get("step") != marked.id:
        return None
    if not same_job(duty, marked):
        return None
    return from_job(duty, to_job(marked, marked_due))


def run_key(automation_id: int, due: date) -> str:
    """What stops a duty automation running twice for one occurrence."""
    return f"duty:{automation_id}:{due.isoformat()}"


def _days(n: int) -> str:
    if n % 7 == 0 and n >= 7:
        weeks = n // 7
        return f"{weeks} week{'s' if weeks != 1 else ''}"
    return f"{n} day{'s' if n != 1 else ''}"


def describe(trigger: Mapping, step_title: str = "") -> str:
    """The trigger in plain words: "3 weeks before each due date"."""
    on = trigger.get("on")
    if on == DUE:
        days = int(trigger.get("days", 0))
        if days == 0:
            return "On each due date"
        if days > 0:
            return f"{_days(days)} before each due date"
        return f"{_days(-days)} after each due date"
    if on == STEP_DONE:
        return f'When "{step_title}" is marked done' if step_title else "When a step is marked done"
    return "When a board member asks for it on the duty's page"
