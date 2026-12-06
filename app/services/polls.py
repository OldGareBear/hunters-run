"""Anonymous polls: who may vote, opening a poll (and telling everyone), counting a vote.

How a vote stays anonymous. Voting does two things in one transaction: it adds a
PollVoter row (this person has voted in this poll) and adds one to the chosen option's
count. Neither row says both who and what, and the voter row has no time on it, so the
database holds no ballot to trace back. Two more rules keep it that way:

- Counts stay hidden from everyone, the board and administrators included, until the
  poll closes, so nobody can watch them move as each person votes.
- A vote isn't written to the audit log.

What this can't hide: when everyone who voted chose the same answer, the result says
what each of them chose. That is true of any secret ballot.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.email.outbox import enqueue
from app.models import Poll, PollOption, PollVoter, User, as_utc
from app.permissions import Perm, has_perm

MAX_QUESTION = 300
MAX_DETAILS = 5000
MAX_OPTION = 200
MIN_OPTIONS = 2
MAX_OPTIONS = 10
MAX_DAYS_OPEN = 366


class PollError(Exception):
    pass


def tz() -> ZoneInfo:
    return ZoneInfo(get_settings().hoa_timezone)


def local_now() -> datetime:
    return datetime.now(tz())


def closes(poll: Poll) -> datetime:
    return as_utc(poll.closes_at)  # type: ignore[return-value]


def opened_year(poll: Poll) -> int:
    """The year a poll opened, in the community's time (the index groups by it)."""
    return as_utc(poll.created_at).astimezone(tz()).year  # type: ignore[union-attr]


def is_open(poll: Poll, now: datetime | None = None) -> bool:
    return (now or utcnow()) < closes(poll)


def voters(db: Session) -> list[User]:
    """Everyone who may vote: active people whose role lets them (owners and the board)."""
    people = db.scalars(select(User).where(User.is_active.is_(True)).order_by(User.email))
    return [u for u in people if has_perm(u, Perm.POLLS_VOTE)]


def has_voted(db: Session, poll: Poll, user: User) -> bool:
    return (
        db.scalar(
            select(PollVoter.id).where(PollVoter.poll_id == poll.id, PollVoter.user_id == user.id)
        )
        is not None
    )


def voted_in(db: Session, user: User) -> set[int]:
    """The polls this person has voted in."""
    return set(db.scalars(select(PollVoter.poll_id).where(PollVoter.user_id == user.id)))


def turnout(db: Session, poll: Poll) -> int:
    return db.scalar(select(func.count(PollVoter.id)).where(PollVoter.poll_id == poll.id)) or 0


def parse_close(day: str, at: str, *, now: datetime | None = None) -> datetime:
    """The closing time from the form's local date and time, as UTC."""
    try:
        d = date.fromisoformat(day.strip())
    except ValueError:
        raise PollError("Choose the day the poll closes.") from None
    try:
        t = time.fromisoformat(at.strip()) if at.strip() else time(23, 59)
    except ValueError:
        raise PollError("Enter the closing time like 8:00 PM.") from None
    when = datetime.combine(d, t, tzinfo=tz())
    now = now or utcnow()
    if when <= now:
        raise PollError("Choose a closing time in the future.")
    if when > now + timedelta(days=MAX_DAYS_OPEN):
        raise PollError("A poll can stay open for up to a year.")
    return when.astimezone(ZoneInfo("UTC"))


def clean_options(labels: list[str]) -> list[str]:
    out: list[str] = []
    for raw in labels:
        label = " ".join(raw.split())
        if not label:
            continue
        if len(label) > MAX_OPTION:
            raise PollError(f"Keep each answer to {MAX_OPTION} characters.")
        if label.lower() in (o.lower() for o in out):
            raise PollError(f'"{label}" is listed twice.')
        out.append(label)
    if len(out) < MIN_OPTIONS:
        raise PollError("Give at least two answers to choose from.")
    if len(out) > MAX_OPTIONS:
        raise PollError(f"A poll can have up to {MAX_OPTIONS} answers.")
    return out


def create(
    db: Session,
    *,
    author: User,
    question: str,
    details: str,
    options: list[str],
    closes_at: datetime,
) -> Poll:
    question = " ".join(question.split())
    if not question:
        raise PollError("Write the question.")
    if len(question) > MAX_QUESTION:
        raise PollError(f"Keep the question to {MAX_QUESTION} characters.")
    details = details.strip()
    if len(details) > MAX_DETAILS:
        raise PollError(f"Keep the details to {MAX_DETAILS:,} characters.")
    labels = clean_options(options)
    poll = Poll(
        question=question,
        details=details,
        closes_at=closes_at,
        created_by_id=author.id,
        eligible_count=len(voters(db)),
        options=[PollOption(position=i, label=label) for i, label in enumerate(labels)],
    )
    db.add(poll)
    db.flush()
    return poll


def close_words(poll: Poll) -> str:
    """When it closes, in the community's time: "Friday, December 11 at 8:00 PM"."""
    local = closes(poll).astimezone(tz())
    clock = local.strftime("%I:%M %p").lstrip("0")
    return f"{local.strftime('%A, %B')} {local.day} at {clock}"


def notify(db: Session, poll: Poll, *, sender: User) -> int:
    """Email everyone who may vote, except those who turned off announcements (they
    still see the poll on the portal). Queued with the poll, so both or neither."""
    base = get_settings().base_url.rstrip("/")
    link = f"{base}/polls/{poll.id}"
    subject = f"New poll: {poll.question}"
    if len(subject) > 200:
        subject = subject[:199].rstrip() + "…"
    paragraphs = [p.strip() for p in poll.details.split("\n\n") if p.strip()]
    sent = 0
    for person in voters(db):
        if person.email_opt_out_announcements:
            continue
        enqueue(
            db,
            to=person.email,
            subject=subject,
            template="poll_open",
            kind="poll",
            question=poll.question,
            details=paragraphs,
            options=[o.label for o in poll.options],
            closes=close_words(poll),
            link=link,
            sender_name=sender.display_name,
        )
        sent += 1
    poll.emailed_count = sent
    return sent


def record_vote(db: Session, poll: Poll, option_id: int, user: User) -> None:
    """Count one vote. Raises PollError if the poll has closed, the answer isn't one of
    its options, or this person has voted already. When two taps race, the unique
    voter row stops the second; its transaction is rolled back, count and all."""
    if not is_open(poll):
        raise PollError("This poll has closed.")
    if option_id not in {o.id for o in poll.options}:
        raise PollError("Choose one of the answers.")
    if has_voted(db, poll, user):
        raise PollError("You've already voted in this poll.")
    db.add(PollVoter(poll_id=poll.id, user_id=user.id))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise PollError("You've already voted in this poll.") from None
    db.execute(
        update(PollOption)
        .where(PollOption.id == option_id, PollOption.poll_id == poll.id)
        .values(votes=PollOption.votes + 1)
        .execution_options(synchronize_session=False)
    )


def close_now(poll: Poll) -> None:
    if not is_open(poll):
        raise PollError("This poll has already closed.")
    poll.closes_at = utcnow()
    poll.closed_early = True


@dataclass(frozen=True)
class Tally:
    option_id: int
    label: str
    votes: int


def tallies(db: Session, poll: Poll) -> list[Tally]:
    """Each option's count, read fresh from the database."""
    rows = db.execute(
        select(PollOption.id, PollOption.label, PollOption.votes)
        .where(PollOption.poll_id == poll.id)
        .order_by(PollOption.position)
    ).all()
    return [Tally(option_id=i, label=label, votes=v) for i, label, v in rows]


def open_unvoted(db: Session, user: User) -> list[Poll]:
    """Open polls this person may vote in and hasn't: what the portal points them to."""
    if not has_perm(user, Perm.POLLS_VOTE):
        return []
    done = voted_in(db, user)
    now = utcnow()
    polls = db.scalars(select(Poll).where(Poll.closes_at > now).order_by(Poll.closes_at))
    return [p for p in polls if p.id not in done and is_open(p, now)]
