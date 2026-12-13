"""Use cases for Hunter, the portal's assistant, for a caller other than the chat page:
asking it a question, and reading what it knows that isn't in a document (the board's notes
for it, and the duties marked done lately).

Hunter's own rules stay where they are (app/services/chat.py and hunter_notes.py): what a
person may read is decided there, by their role, the same for the website and an app. This
module only checks who may ask and hands back plain views.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Conversation, as_utc
from app.permissions import Perm
from app.services import chat as chat_service
from app.services import hunter_notes
from app.usecases.base import Actor, NotAllowed, NotFound, UseCaseError

MAX_QUESTION = 4000
MAX_DAYS = hunter_notes.DONE_DAYS


@dataclass(frozen=True)
class Citation:
    """A passage an answer rests on; `n` is the [n] marker in the answer's text."""

    n: int
    document_id: int
    title: str
    page: int | None
    quote: str


@dataclass(frozen=True)
class Answer:
    """Hunter's answer. `answered` is false when it found nothing to answer from, or
    couldn't answer just now; the text then says what to do instead."""

    conversation_id: int
    answer: str
    answered: bool
    citations: tuple[Citation, ...]


@dataclass(frozen=True)
class Note:
    """Something the board wants Hunter to know with every question."""

    title: str
    body: str
    for_board_only: bool
    ends_on: date | None
    updated_at: datetime


@dataclass(frozen=True)
class FinishedDuty:
    """A due date of a calendar duty someone marked done, with what they wrote."""

    duty_id: int
    title: str
    due: date
    done_at: datetime
    note: str


def _conversation(db: Session, actor: Actor, conversation_id: int | None) -> Conversation:
    if conversation_id is None:
        conv = Conversation(user_id=actor.user.id)
        db.add(conv)
        db.flush()
        return conv
    conv = db.scalar(
        select(Conversation).where(
            Conversation.id == conversation_id, Conversation.user_id == actor.user.id
        )
    )
    if conv is None:
        # The same answer whether it doesn't exist or is someone else's.
        raise NotFound("That conversation isn't one of yours.")
    return conv


def ask(db: Session, actor: Actor, question: str, *, conversation_id: int | None = None) -> Answer:
    """Ask Hunter, as the chat page does: it answers from what this person may read, with
    citations, and the turn is kept in their Hunter conversations. Pass conversation_id to
    follow up on an earlier answer. It counts toward the same limits as the chat page."""
    actor.require(Perm.CHAT)
    question = question.strip()
    if not question:
        raise UseCaseError("Ask a question.")
    if len(question) > MAX_QUESTION:
        raise UseCaseError(f"Keep the question under {MAX_QUESTION} characters.")
    conv = _conversation(db, actor, conversation_id)
    try:
        reply = chat_service.ask(db, actor.user, conv, question, with_tools=False)
    except chat_service.LimitReached as reached:
        db.rollback()
        raise UseCaseError(str(reached), code="limit_reached") from None
    return Answer(
        conversation_id=conv.id,
        answer=reply.content,
        answered=bool(reply.answered),
        citations=tuple(
            Citation(c["n"], c["document_id"], c["title"], c.get("page"), c.get("quote", ""))
            for c in (reply.citations or [])
        ),
    )


def notes(db: Session, actor: Actor) -> tuple[Note, ...]:
    """The board's notes Hunter uses when this person asks, newest first: the board-only
    ones only for the board and management."""
    actor.require(Perm.CHAT)
    return tuple(
        Note(
            title=n.title,
            body=n.body,
            for_board_only=n.audience != "everyone",
            ends_on=n.ends_on,
            updated_at=as_utc(n.updated_at),
        )
        for n in hunter_notes.for_user(db, actor.user)
    )


def sees_finished(actor: Actor) -> bool:
    """Whether this person sees what was marked done: the board and management."""
    return hunter_notes.inside(actor.user)


def finished(db: Session, actor: Actor, *, days: int = 90) -> tuple[FinishedDuty, ...]:
    """Duties marked done in the last `days`, newest first, as Hunter knows them. Only for
    the board and management, as Hunter gives it only to them."""
    if not sees_finished(actor):
        raise NotAllowed("Only the board and management see what was marked done.")
    if not 1 <= days <= MAX_DAYS:
        raise UseCaseError(f"Ask for between 1 and {MAX_DAYS} days.")
    return tuple(
        FinishedDuty(
            duty_id=row.duty_id,
            title=row.duty.title,
            due=row.due,
            done_at=as_utc(row.completed_at),
            note=row.note or "",
        )
        for row in hunter_notes.finished(db, actor.user, days=days)
    )
