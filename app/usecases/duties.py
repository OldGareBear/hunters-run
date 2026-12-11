"""Use cases for the duty calendar: what's overdue and coming due, the action items
waiting to go on it (suggested duties), and closing either.

The duty calendar is the board's and management's working list, so reading it takes the
same permission as managing it. Marking a duty done, or marking an action item done,
adding it to the calendar or rejecting it, does what the Duties page and the links in
the weekly review email do, and is audited the same way, so a closed item doesn't come
back in the review.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from app.audit import audit
from app.models import Duty, DutySuggestion
from app.permissions import Perm
from app.services import duties as svc
from app.services import duty_suggestions as suggestions
from app.usecases.base import Actor, Done, NotFound, UseCaseError

MAX_NOTE = svc.MAX_NOTE
DONE, ADD, REJECT = "done", "add", "reject"
CHOICES = (DONE, ADD, REJECT)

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


@dataclass(frozen=True)
class ActionItem:
    """Something someone agreed or was asked to do, found in minutes, other documents or
    email, waiting to be put on the calendar, marked done or rejected."""

    id: int
    title: str
    details: str
    due: date
    repeat: str  # "none" for a one-time item
    owners: tuple[str, ...]  # who it's likely for, as names or groups
    why: str  # where it was found
    source: str  # minutes | review (the weekly review) | documents | common


def action_items(db: Session, actor: Actor) -> tuple[ActionItem, ...]:
    """Open action items and suggested duties this person may see, soonest first."""
    actor.require(Perm.DUTIES_MANAGE)
    names = svc.assignee_choices(db).names()
    return tuple(
        ActionItem(
            id=s.id,
            title=s.title,
            details=s.details or "",
            due=s.due,
            repeat=s.repeat,
            owners=tuple(svc.owner_label(o, names) for o in s.owners or []),
            why=s.why or "",
            source=s.source,
        )
        for s in suggestions.open_for(db, actor.user)
    )


def _note(note: str) -> str:
    return " ".join(note.split())[:MAX_NOTE]


def mark_done(db: Session, actor: Actor, duty_id: int, due: date, *, note: str = "") -> Done:
    """Mark one due date of a calendar duty done, early or late, with an optional note."""
    actor.require(Perm.DUTIES_MANAGE)
    duty = db.get(Duty, duty_id)
    if duty is None:
        raise NotFound("That duty isn't on the calendar.")
    if due in svc.marked(db).get(duty.id, {}):
        return Done(f'"{duty.title}" was already marked done for that date.', duty.id)
    note = _note(note)
    try:
        svc.mark_done(db, duty, due, by=actor.user, today=svc.local_today(), note=note)
    except svc.DutyError as exc:
        raise UseCaseError(str(exc)) from None
    audit(db, "duty.done", actor=actor.user, target_type="duty", target_id=duty.id,
          ip=actor.ip, due=due.isoformat(), note=note[:300])  # fmt: skip
    db.commit()
    return Done(f'Marked "{duty.title}" done for {due:%B} {due.day}, {due.year}.', duty.id)


def close_action_item(
    db: Session, actor: Actor, item_id: int, choice: str, *, note: str = "", title: str = ""
) -> Done:
    """Mark an action item done (it goes on the calendar as done), add it to the calendar
    (as it is, or under new wording, as the Duties page's form allows), or reject it.
    Either way it won't be suggested or come up in the weekly review again."""
    actor.require(Perm.DUTIES_MANAGE)
    if choice not in CHOICES:
        raise UseCaseError("Choose done, add or reject.")
    row = db.get(DutySuggestion, item_id)
    if row is None or not suggestions.may_see(actor.user, row, db):
        raise NotFound("That action item isn't on the list.")
    if row.status != "open":
        raise UseCaseError("That action item was already decided.")
    note = _note(note)
    title = " ".join(title.split())
    if title and choice != ADD:
        raise UseCaseError("New wording only goes with add.")
    duty = None
    try:
        if choice == DONE:
            duty = suggestions.add_as_done(db, row, by=actor.user, today=svc.local_today(),
                                           note=note)  # fmt: skip
            message = f'Marked "{row.title}" done. It won\u2019t come up in the review again.'
        elif choice == ADD:
            values = suggestions.form_values(row)
            if title:
                values["title"] = title
            fields = svc.parse_fields(**values)
            duty = svc.save(db, fields, by=actor.user)
            db.flush()
            suggestions.decide(db, row, actor.user, duty=duty, note=note)
            due = fields.first_due
            message = f'Added "{duty.title}" to the calendar, due {due:%B} {due.day}, {due.year}.'
        else:
            suggestions.decide(db, row, actor.user, duty=None, note=note)
            message = f'Rejected "{row.title}". It won\u2019t be suggested or come up again.'
    except (ValueError, svc.DutyError) as exc:
        raise UseCaseError(str(exc)) from None
    action = {DONE: "done", ADD: "added", REJECT: "dismissed"}[choice]
    audit(db, f"duty_suggestion.{action}", actor=actor.user, target_type="duty_suggestion",
          target_id=row.id, ip=actor.ip, note=note[:300],
          duty=duty.id if duty else None)  # fmt: skip
    db.commit()
    return Done(message, row.id)
