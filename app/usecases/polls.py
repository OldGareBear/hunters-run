"""Use cases for anonymous polls: the board opens one and everyone who may vote hears
about it; each owner votes once; when it closes, everyone sees the results.

Anyone signed in to the community can see its polls. Results stay hidden from everyone,
the board included, until a poll closes. See app/services/polls.py for how a vote is
counted without being tied to the person who cast it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.models import Poll
from app.permissions import Perm, has_perm
from app.services import polls as svc
from app.usecases.base import Actor, Done, NotFound, Person, UseCaseError

# The limits a poll must keep to, for a client to tell people before they send one.
MAX_QUESTION = svc.MAX_QUESTION
MAX_DETAILS = svc.MAX_DETAILS
MAX_OPTION = svc.MAX_OPTION
MIN_OPTIONS = svc.MIN_OPTIONS
MAX_OPTIONS = svc.MAX_OPTIONS

# --- What callers get back ---------------------------------------------------------------


@dataclass(frozen=True)
class Choice:
    id: int
    label: str


@dataclass(frozen=True)
class Result:
    option_id: int
    label: str
    votes: int
    percent: float  # of the votes cast, to one decimal place


@dataclass(frozen=True)
class PollSummary:
    id: int
    question: str
    is_open: bool
    closes_at: datetime  # UTC
    closes_words: str  # in the community's time: "Friday, December 11 at 8:00 PM"
    year: int  # the year it opened, in the community's time
    may_vote: bool  # this person is an owner and the poll is open and they haven't voted
    voted: bool  # this person has voted in it
    votes_cast: int
    eligible: int  # how many could vote when it opened


@dataclass(frozen=True)
class PollView:
    summary: PollSummary
    details: str
    choices: tuple[Choice, ...]
    # The counts, once the poll has closed; empty while it's open.
    results: tuple[Result, ...]
    closed_early: bool
    asked_by: Person | None
    may_close: bool


def _summary(db: Session, poll: Poll, actor: Actor, voted: set[int]) -> PollSummary:
    is_open = svc.is_open(poll)
    did = poll.id in voted
    return PollSummary(
        id=poll.id,
        question=poll.question,
        is_open=is_open,
        closes_at=svc.closes(poll),
        closes_words=svc.close_words(poll),
        year=svc.opened_year(poll),
        may_vote=is_open and not did and has_perm(actor.user, Perm.POLLS_VOTE),
        voted=did,
        votes_cast=svc.turnout(db, poll),
        eligible=poll.eligible_count,
    )


def _poll(db: Session, poll_id: int) -> Poll:
    poll = db.scalar(select(Poll).where(Poll.id == poll_id))
    if poll is None:
        raise NotFound("That poll isn't here any more.")
    return poll


# --- Reading --------------------------------------------------------------------------------


def list_polls(db: Session, actor: Actor) -> tuple[PollSummary, ...]:
    """Every poll, newest first."""
    voted = svc.voted_in(db, actor.user)
    polls = db.scalars(select(Poll).order_by(Poll.created_at.desc(), Poll.id.desc()))
    return tuple(_summary(db, p, actor, voted) for p in polls)


def waiting_for_me(db: Session, actor: Actor) -> tuple[PollSummary, ...]:
    """Open polls this person may vote in and hasn't yet, closing soonest first."""
    voted = svc.voted_in(db, actor.user)
    return tuple(_summary(db, p, actor, voted) for p in svc.open_unvoted(db, actor.user))


def get_poll(db: Session, actor: Actor, poll_id: int) -> PollView:
    poll = _poll(db, poll_id)
    summary = _summary(db, poll, actor, svc.voted_in(db, actor.user))
    results: tuple[Result, ...] = ()
    if not summary.is_open:
        tallies = svc.tallies(db, poll)
        total = sum(t.votes for t in tallies)
        results = tuple(
            Result(
                option_id=t.option_id,
                label=t.label,
                votes=t.votes,
                percent=round(100 * t.votes / total, 1) if total else 0.0,
            )
            for t in tallies
        )
    return PollView(
        summary=summary,
        details=poll.details,
        choices=tuple(Choice(id=o.id, label=o.label) for o in poll.options),
        results=results,
        closed_early=poll.closed_early,
        asked_by=Person.of(poll.created_by),
        may_close=summary.is_open and has_perm(actor.user, Perm.POLLS_CREATE),
    )


# --- Changing -------------------------------------------------------------------------------


def create_poll(
    db: Session,
    actor: Actor,
    *,
    question: str,
    details: str = "",
    options: list[str],
    closes_on: str,
    closes_time: str = "",
) -> Done:
    """Open a poll now, until the chosen local date and time, and queue an email to
    everyone who may vote. The caller sends the queued email after this returns."""
    actor.require(Perm.POLLS_CREATE)
    try:
        closes_at = svc.parse_close(closes_on, closes_time)
        poll = svc.create(
            db,
            author=actor.user,
            question=question,
            details=details,
            options=options,
            closes_at=closes_at,
        )
    except svc.PollError as exc:
        raise UseCaseError(str(exc)) from None
    sent = svc.notify(db, poll, sender=actor.user)
    audit(db, "poll.opened", actor=actor.user, target_type="poll", target_id=poll.id,
          ip=actor.ip, question=poll.question, options=len(poll.options),
          closes_at=closes_at.isoformat(), emailed=sent)  # fmt: skip
    db.commit()
    people = f"{sent} {'person' if sent == 1 else 'people'}"
    return Done(f"Your poll is open until {svc.close_words(poll)}. Emailed {people}.", poll.id)


def vote(db: Session, actor: Actor, poll_id: int, option_id: int) -> Done:
    """Count this person's vote. Not audited, on purpose: the log would tie them to it."""
    actor.require(Perm.POLLS_VOTE)
    poll = _poll(db, poll_id)
    try:
        svc.record_vote(db, poll, option_id, actor.user)
    except svc.PollError as exc:
        raise UseCaseError(str(exc)) from None
    db.commit()
    return Done(
        f"Thanks, your vote is in. Results show when the poll closes {svc.close_words(poll)}.",
        poll.id,
    )


def close_poll(db: Session, actor: Actor, poll_id: int) -> Done:
    """Close a poll before its time. Its results show to everyone from then on."""
    actor.require(Perm.POLLS_CREATE)
    poll = _poll(db, poll_id)
    try:
        svc.close_now(poll)
    except svc.PollError as exc:
        raise UseCaseError(str(exc)) from None
    audit(db, "poll.closed_early", actor=actor.user, target_type="poll", target_id=poll.id,
          ip=actor.ip, question=poll.question)  # fmt: skip
    db.commit()
    return Done("The poll is closed and its results are up.", poll.id)
