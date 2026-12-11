"""Use cases for owners' feedback on management: an owner reads what the page is for and
leaves a note; the board reads every note, with who wrote it and what the board's
summary did with it. How notes reach the board, and only in board-meeting weeks, is in
app/services/management_feedback.py.

Management never sees a note: neither permission is ever given to management.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.orm import Session

from app.audit import audit
from app.config import get_settings
from app.models import ManagementFeedback, as_utc
from app.permissions import Perm, has_perm
from app.services import management_feedback as svc
from app.services.reservations import tz
from app.usecases.base import Actor, Done, NotFound, Person, UseCaseError

MAX_CHARS = svc.MAX_CHARS
MIN_CHARS = svc.MIN_CHARS


@dataclass(frozen=True)
class MyNote:
    id: int
    sent_at: datetime  # UTC
    sent_words: str  # in the community's time: "December 11, 2026"
    text: str


@dataclass(frozen=True)
class OwnerPage:
    hoa_name: str
    next_open_meeting: str  # "Thursday, December 17 at 7 PM", or "" when none is set
    may_send: bool  # under this week's limit
    per_week: int
    mine: tuple[MyNote, ...]  # this person's own notes, newest first


@dataclass(frozen=True)
class BoardNote:
    id: int
    author: Person | None  # None once their account is gone
    unit: str
    sent_at: datetime  # UTC
    sent_words: str
    text: str
    # What the board's email did with it: "Not in an email yet", "In the summary for the
    # week of December 14", or "Left out of the summary for the week of December 14:
    # abusive".
    status: str


def _enabled() -> None:
    if not svc.enabled():
        raise NotFound("Feedback on management is turned off.")


def _words(at: datetime) -> str:
    local = as_utc(at).astimezone(tz())
    return f"{local:%B} {local.day}, {local.year}"


def _today() -> date:
    return datetime.now(tz()).date()


def owner_page(db: Session, actor: Actor) -> OwnerPage:
    """What the owner's page shows: the next open meeting, and their own notes."""
    _enabled()
    actor.require(Perm.MANAGEMENT_FEEDBACK_GIVE)
    s = get_settings()
    from app.services.weekly_review import meeting_view

    meeting = svc.next_open_meeting(db, _today())
    return OwnerPage(
        hoa_name=s.hoa_name,
        next_open_meeting=meeting_view(meeting)["when"] if meeting else "",
        may_send=svc.sent_this_week(db, actor.user) < s.management_feedback_per_week,
        per_week=s.management_feedback_per_week,
        mine=tuple(
            MyNote(
                id=n.id, sent_at=as_utc(n.created_at), sent_words=_words(n.created_at), text=n.body
            )  # fmt: skip
            for n in svc.mine(db, actor.user)
        ),
    )


def send(db: Session, actor: Actor, *, text: str) -> Done:
    """Leave a note for the board."""
    _enabled()
    actor.require(Perm.MANAGEMENT_FEEDBACK_GIVE)
    text = (text or "").strip()
    if len(text) < MIN_CHARS:
        raise UseCaseError("Please say what happened, in a sentence or two.")
    if len(text) > MAX_CHARS:
        raise UseCaseError(f"Please keep it under {MAX_CHARS:,} characters.")
    limit = get_settings().management_feedback_per_week
    if svc.sent_this_week(db, actor.user) >= limit:
        raise UseCaseError(
            f"You've left {limit} notes this week, the most for seven days. "
            "You can leave another next week.",
            code="limit",
        )
    row = svc.add(db, actor.user, text)
    # That a note was left, never what it says.
    audit(db, "management_feedback.sent", actor=actor.user, ip=actor.ip,
          target_type="management_feedback", target_id=row.id)  # fmt: skip
    db.commit()
    return Done("Thank you. The board will review your feedback.", row.id)


def _status(n: ManagementFeedback) -> str:
    if n.reported_on is None:
        return "Not in a board email yet"
    week = f"the week of {n.reported_on:%B} {n.reported_on.day}"
    if n.outcome == svc.SUMMARIZED:
        return f"In the summary for {week}"
    reason = svc.LEFT_OUT.get(n.outcome)
    return f"Left out of the summary for {week}: {reason}" if reason else f"Reported {week}"


def board_list(db: Session, actor: Actor) -> tuple[BoardNote, ...]:
    """Every note, newest first, for the board."""
    _enabled()
    actor.require(Perm.MANAGEMENT_FEEDBACK_READ)
    return tuple(
        BoardNote(
            id=n.id,
            author=Person.of(n.author),
            unit=n.author.unit if n.author else "",
            sent_at=as_utc(n.created_at),
            sent_words=_words(n.created_at),
            text=n.body,
            status=_status(n),
        )
        for n in svc.everything(db)
    )


def may_give(actor: Actor) -> bool:
    """Whether to show this person the way to the owners' page."""
    return svc.enabled() and has_perm(actor.user, Perm.MANAGEMENT_FEEDBACK_GIVE)
