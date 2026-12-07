"""Use cases for the links in the weekly review email: see an item, and close it.

Each item in the review is a calendar duty or a suggested duty. The link under it names
the item and the person it was sent to (app/services/review_links.py), so whoever holds
it, an account or a management notify address with none, can mark the item done (with
a note, such as "Notices went out to owners in August"), and people who keep the
calendar can add a suggestion to it or reject it. Either way the record lands on the
calendar and the suggestion list, which the review, the newsletter and Hunter all read,
so a closed item doesn't come back.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.models import Duty, DutyInstance, DutySuggestion, User
from app.services import duties as duty_service
from app.services import duty_suggestions
from app.services import review_links as links
from app.usecases.base import Done, NotAllowed, NotFound, UseCaseError

MAX_NOTE = duty_service.MAX_NOTE


class LinkExpired(UseCaseError):
    code = "link_expired"


@dataclass(frozen=True)
class ReviewItem:
    """One item from the review email, as its link's holder sees it."""

    kind: str  # "duty" or "suggestion"
    title: str
    details: str
    due: date | None
    state: str  # open | done | added | rejected | withdrawn
    closed_by: str  # who closed it: a name, or an address
    closed_on: date | None
    note: str  # what they said when they closed it
    choices: tuple[str, ...]  # what the holder may do now: done, add, reject
    sent_to: str  # the address the link was sent to


def _open(db: Session, token: str) -> tuple[links.Link, links.Holder]:
    try:
        link = links.read(token)
    except links.LinkError as exc:
        raise LinkExpired(str(exc)) from None
    who = links.holder(db, link.email)
    if who is None:
        raise NotAllowed(
            "That link was for someone no longer on the board or with management. "
            "The item is on the Duties page."
        )
    return link, who


def _instance(db: Session, duty_id: int, due: date | None) -> DutyInstance | None:
    if due is None:
        return None
    return db.scalar(
        select(DutyInstance).where(DutyInstance.duty_id == duty_id, DutyInstance.due == due)
    )


def _who(user, email: str) -> str:
    if user is not None:
        return user.full_name or user.email
    return email


def _suggestion(db: Session, link: links.Link, who: links.Holder) -> DutySuggestion:
    row = db.get(DutySuggestion, link.item_id)
    if row is None or not links.may_see(db, who, row):
        raise NotFound("That item isn't on the list any more.")
    return row


def _duty(db: Session, link: links.Link) -> Duty:
    duty = db.get(Duty, link.item_id)
    if duty is None or link.due is None:
        raise NotFound("That duty isn't on the calendar any more.")
    return duty


def show(db: Session, token: str) -> ReviewItem:
    link, who = _open(db, token)
    if link.kind == links.DUTY:
        duty = _duty(db, link)
        row = _instance(db, duty.id, link.due)
        return ReviewItem(
            kind=link.kind,
            title=duty.title,
            details=duty.details or "",
            due=link.due,
            state="done" if row else "open",
            closed_by=_who(row.completed_by, row.completed_by_email) if row else "",
            closed_on=row.completed_at.date() if row else None,
            note=row.note if row else "",
            choices=() if row else links.choices(who, link.kind),
            sent_to=link.email,
        )
    s = _suggestion(db, link, who)
    state = {"open": "open", "added": "added", "dismissed": "rejected"}.get(s.status, s.status)
    note = s.decision_note
    if s.status == "added" and s.duty_id:
        done = db.scalars(select(DutyInstance).where(DutyInstance.duty_id == s.duty_id)).first()
        if done is not None:
            state, note = "done", done.note or note
    if s.status == "withdrawn":
        note = s.review_note
    return ReviewItem(
        kind=link.kind,
        title=s.title,
        details=s.details or "",
        due=s.due,
        state=state,
        closed_by=(
            _who(db.get(User, s.decided_by_id) if s.decided_by_id else None, s.decided_by_email)
            if s.status != "open"
            else ""
        ),
        closed_on=s.decided_at.date() if s.decided_at else None,
        note=note,
        choices=links.choices(who, link.kind) if s.status == "open" else (),
        sent_to=link.email,
    )


def act(db: Session, token: str, choice: str, *, note: str = "", ip: str = "") -> Done:
    """Do `choice` (done, add or reject) to the item the link names."""
    link, who = _open(db, token)
    if choice not in links.choices(who, link.kind):
        raise NotAllowed("That isn't something this link can do.")
    note = " ".join(note.split())[:MAX_NOTE]
    today = duty_service.local_today()
    if link.kind == links.DUTY:
        duty = _duty(db, link)
        if _instance(db, duty.id, link.due) is not None:
            return Done("It was already marked done.", duty.id)
        try:
            duty_service.mark_done(db, duty, link.due, by=who.user, today=today,
                                   by_email=who.email, note=note)  # fmt: skip
        except duty_service.DutyError as exc:
            raise UseCaseError(str(exc)) from None
        audit(db, "duty.done", actor=who.user, target_type="duty", target_id=duty.id, ip=ip,
              due=link.due.isoformat(), by=who.email, via="review email",
              note=note[:300])  # fmt: skip
        db.commit()
        return Done("Marked done. It won't come up in the review again.", duty.id)

    s = _suggestion(db, link, who)
    if s.status != "open":
        return Done("That item was already decided.", s.id)
    try:
        if choice == links.DONE:
            duty = duty_suggestions.add_as_done(db, s, by=who.user, today=today,
                                                by_email=who.email, note=note)  # fmt: skip
            message = "Marked done. It won't come up in the review again."
        elif choice == links.ADD:
            fields = duty_service.parse_fields(**duty_suggestions.form_values(s))
            duty = duty_service.save(db, fields, by=who.user)
            db.flush()
            duty_suggestions.decide(db, s, who.user, duty=duty)
            message = f"Added to the calendar, due {fields.first_due:%B} {fields.first_due.day}."
        else:
            duty = None
            duty_suggestions.decide(db, s, who.user, duty=None, by_email=who.email, note=note)
            message = "Rejected. It won't be suggested or come up in the review again."
    except (ValueError, duty_service.DutyError) as exc:
        raise UseCaseError(str(exc)) from None
    action = {links.DONE: "done", links.ADD: "added", links.REJECT: "dismissed"}[choice]
    audit(db, f"duty_suggestion.{action}", actor=who.user, target_type="duty_suggestion",
          target_id=s.id, ip=ip, by=who.email, via="review email", note=note[:300],
          duty=duty.id if duty else None)  # fmt: skip
    db.commit()
    return Done(message, s.id)
