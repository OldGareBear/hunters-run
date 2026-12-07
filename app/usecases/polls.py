"""Use cases for anonymous polls: the board drafts one, edits it, and publishes it, which
tells everyone who may vote; each household votes once; when it closes, everyone sees
the results. The board can move an open poll's closing time, or close it early.

Drafts are seen only by the board. Anyone signed in to the community can see published
polls. Results stay hidden from everyone, the board included, until a poll closes. See
app/services/polls.py for how a vote is counted without being tied to who cast it.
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
MAX_BACKGROUND = svc.MAX_BACKGROUND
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
    is_draft: bool  # only the board sees it until it's published
    is_open: bool  # published and not yet closed
    closes_at: datetime  # UTC
    closes_words: str  # in the community's time: "Friday, December 11 at 8:00 PM"
    year: int  # the year it opened (or was drafted), in the community's time
    may_vote: bool  # the poll is open, this person may vote, and their household hasn't
    voted: bool  # this person's household has voted in it (by them or someone at home)
    votes_cast: int  # households that have voted
    eligible: int  # households that could vote when it was published


@dataclass(frozen=True)
class PollView:
    summary: PollSummary
    background: str
    choices: tuple[Choice, ...]
    # The counts, once the poll has closed; empty while it's a draft or open.
    results: tuple[Result, ...]
    closed_early: bool
    asked_by: Person | None
    may_edit: bool  # a draft, and this person is on the board
    may_change_close: bool  # open, and this person is on the board
    may_close: bool  # the same: close it early


def _board(actor: Actor) -> bool:
    return has_perm(actor.user, Perm.POLLS_CREATE)


def _summary(db: Session, poll: Poll, actor: Actor, voted: set[int]) -> PollSummary:
    is_open = svc.is_open(poll)
    did = poll.id in voted
    return PollSummary(
        id=poll.id,
        question=poll.question,
        is_draft=svc.is_draft(poll),
        is_open=is_open,
        closes_at=svc.closes(poll),
        closes_words=svc.close_words(poll),
        year=svc.opened_year(poll),
        may_vote=is_open and not did and has_perm(actor.user, Perm.POLLS_VOTE),
        voted=did,
        votes_cast=svc.turnout(db, poll),
        eligible=poll.eligible_count,
    )


def _poll(db: Session, actor: Actor, poll_id: int) -> Poll:
    """The poll, if this person may see it: a draft only shows to the board."""
    poll = db.scalar(select(Poll).where(Poll.id == poll_id))
    if poll is None or (svc.is_draft(poll) and not _board(actor)):
        raise NotFound("That poll isn't here any more.")
    return poll


def _checked(call):
    try:
        return call()
    except svc.PollError as exc:
        raise UseCaseError(str(exc)) from None


# --- Reading --------------------------------------------------------------------------------


def list_polls(db: Session, actor: Actor) -> tuple[PollSummary, ...]:
    """Every poll this person may see, newest first: the board sees drafts too."""
    voted = svc.voted_in(db, actor.user)
    query = select(Poll).order_by(Poll.created_at.desc(), Poll.id.desc())
    if not _board(actor):
        query = query.where(Poll.published_at.is_not(None))
    return tuple(_summary(db, p, actor, voted) for p in db.scalars(query))


def waiting_for_me(db: Session, actor: Actor) -> tuple[PollSummary, ...]:
    """Open polls this person may vote in and their household hasn't, closing soonest
    first."""
    voted = svc.voted_in(db, actor.user)
    return tuple(_summary(db, p, actor, voted) for p in svc.open_unvoted(db, actor.user))


def get_poll(db: Session, actor: Actor, poll_id: int) -> PollView:
    poll = _poll(db, actor, poll_id)
    summary = _summary(db, poll, actor, svc.voted_in(db, actor.user))
    results: tuple[Result, ...] = ()
    if not summary.is_draft and not summary.is_open:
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
    board = _board(actor)
    return PollView(
        summary=summary,
        background=poll.background,
        choices=tuple(Choice(id=o.id, label=o.label) for o in poll.options),
        results=results,
        closed_early=poll.closed_early,
        asked_by=Person.of(poll.created_by),
        may_edit=summary.is_draft and board,
        may_change_close=summary.is_open and board,
        may_close=summary.is_open and board,
    )


# --- Changing -------------------------------------------------------------------------------


def create_poll(
    db: Session,
    actor: Actor,
    *,
    question: str,
    background: str = "",
    options: list[str],
    closes_on: str,
    closes_time: str = "",
    publish: bool = False,
) -> Done:
    """Save a poll as a draft only the board sees, or with `publish`, open it now and
    queue an email to everyone who may vote (the caller sends it after this returns)."""
    actor.require(Perm.POLLS_CREATE)
    poll = _checked(
        lambda: svc.create(
            db,
            author=actor.user,
            question=question,
            background=background,
            options=options,
            closes_at=svc.parse_close(closes_on, closes_time),
        )
    )
    audit(db, "poll.drafted", actor=actor.user, target_type="poll", target_id=poll.id,
          ip=actor.ip, question=poll.question)  # fmt: skip
    if publish:
        return _publish(db, actor, poll)
    db.commit()
    return Done(
        "Saved as a draft. Only the board can see it until you publish it, which emails "
        "every owner.",
        poll.id,
    )


def update_poll(
    db: Session,
    actor: Actor,
    poll_id: int,
    *,
    question: str | None = None,
    background: str | None = None,
    options: list[str] | None = None,
    closes_on: str | None = None,
    closes_time: str | None = None,
) -> Done:
    """Change a poll. A draft can change in every way (leave out what stays the same).
    Once published, only the closing time can move, later or earlier, while the poll is
    open and the new time is still to come."""
    actor.require(Perm.POLLS_CREATE)
    poll = _poll(db, actor, poll_id)
    closes_at = svc.closes(poll)
    if closes_on is not None or closes_time is not None:
        day = closes_on if closes_on is not None else closes_at.astimezone(svc.tz()).date()
        closes_at = _checked(lambda: svc.parse_close(str(day), closes_time or ""))
    if svc.is_draft(poll):
        _checked(
            lambda: svc.edit_draft(
                poll,
                question=poll.question if question is None else question,
                background=poll.background if background is None else background,
                options=[o.label for o in poll.options] if options is None else options,
                closes_at=closes_at,
            )
        )
        audit(db, "poll.draft_edited", actor=actor.user, target_type="poll",
              target_id=poll.id, ip=actor.ip, question=poll.question)  # fmt: skip
        db.commit()
        return Done("Saved your changes to the draft.", poll.id)
    if any(v is not None for v in (question, background, options)):
        raise UseCaseError("Once a poll is published, only its closing time can change.")
    if closes_on is None and closes_time is None:
        raise UseCaseError("Choose the new closing day and time.")
    before = _checked(lambda: svc.change_close(poll, closes_at))
    audit(db, "poll.closing_changed", actor=actor.user, target_type="poll", target_id=poll.id,
          ip=actor.ip, question=poll.question, before=before.isoformat(),
          after=closes_at.isoformat())  # fmt: skip
    db.commit()
    return Done(f"The poll now closes {svc.close_words(poll)}.", poll.id)


def publish_poll(db: Session, actor: Actor, poll_id: int) -> Done:
    """Open a draft to everyone who may vote and queue an email to each of them (the
    caller sends it after this returns)."""
    actor.require(Perm.POLLS_CREATE)
    return _publish(db, actor, _poll(db, actor, poll_id))


def _publish(db: Session, actor: Actor, poll: Poll) -> Done:
    _checked(lambda: svc.publish(db, poll))
    sent = svc.notify(db, poll, sender=actor.user)
    audit(db, "poll.opened", actor=actor.user, target_type="poll", target_id=poll.id,
          ip=actor.ip, question=poll.question, options=len(poll.options),
          closes_at=svc.closes(poll).isoformat(), emailed=sent)  # fmt: skip
    db.commit()
    people = f"{sent} {'person' if sent == 1 else 'people'}"
    return Done(f"Your poll is open until {svc.close_words(poll)}. Emailed {people}.", poll.id)


def delete_draft(db: Session, actor: Actor, poll_id: int) -> Done:
    actor.require(Perm.POLLS_CREATE)
    poll = _poll(db, actor, poll_id)
    question = poll.question
    _checked(lambda: svc.delete_draft(db, poll))
    audit(db, "poll.draft_deleted", actor=actor.user, target_type="poll", target_id=poll_id,
          ip=actor.ip, question=question)  # fmt: skip
    db.commit()
    return Done("Deleted the draft.")


def vote(db: Session, actor: Actor, poll_id: int, option_id: int) -> Done:
    """Count this person's household's vote. Not audited, on purpose: the log would tie
    them to it."""
    actor.require(Perm.POLLS_VOTE)
    poll = _poll(db, actor, poll_id)
    _checked(lambda: svc.record_vote(db, poll, option_id, actor.user))
    db.commit()
    return Done(
        "Thanks, your household's vote is in. Results show when the poll closes "
        f"{svc.close_words(poll)}.",
        poll.id,
    )


def close_poll(db: Session, actor: Actor, poll_id: int) -> Done:
    """Close a poll before its time. Its results show to everyone from then on."""
    actor.require(Perm.POLLS_CREATE)
    poll = _poll(db, actor, poll_id)
    _checked(lambda: svc.close_now(poll))
    audit(db, "poll.closed_early", actor=actor.user, target_type="poll", target_id=poll.id,
          ip=actor.ip, question=poll.question)  # fmt: skip
    db.commit()
    return Done("The poll is closed and its results are up.", poll.id)
