"""Anonymous polls: who may vote, drafting and publishing a poll (and telling everyone),
counting a vote.

A poll starts as a draft only the board sees, which the board can edit freely. Publishing
it opens it to everyone who may vote and emails them. After that only its closing time
can change, and only while it's open.

One vote per household: User.household is a unit (everyone sharing it is one household)
or, for someone with no unit, that person alone. Each person who may vote is emailed and
can vote, but the first vote from a household is its vote.

How a vote stays anonymous. Voting does two things in one transaction: it adds a
PollVoter row (this household has voted in this poll) and adds one to the chosen
option's count. Neither row says both who and what, the voter row names no person and
has no time on it, so the database holds no ballot to trace back. Two more rules keep
it that way:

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
MAX_BACKGROUND = 5000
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


def is_draft(poll: Poll) -> bool:
    return poll.published_at is None


def opened_year(poll: Poll) -> int:
    """The year a poll opened (or was drafted), in the community's time: the index
    groups by it."""
    when = poll.published_at or poll.created_at
    return as_utc(when).astimezone(tz()).year  # type: ignore[union-attr]


def is_open(poll: Poll, now: datetime | None = None) -> bool:
    return not is_draft(poll) and (now or utcnow()) < closes(poll)


def voters(db: Session) -> list[User]:
    """Everyone who may vote: active people whose role lets them (owners and the board)."""
    people = db.scalars(select(User).where(User.is_active.is_(True)).order_by(User.email))
    return [u for u in people if has_perm(u, Perm.POLLS_VOTE)]


def households(db: Session) -> int:
    """How many households may vote: each unit once, and each person with no unit."""
    return len({u.household for u in voters(db)})


def has_voted(db: Session, poll: Poll, user: User) -> bool:
    """Whether this person's household has voted in the poll."""
    found = select(PollVoter.id).where(
        PollVoter.poll_id == poll.id, PollVoter.household == user.household
    )
    return db.scalar(found) is not None


def voted_in(db: Session, user: User) -> set[int]:
    """The polls this person's household has voted in."""
    return set(db.scalars(select(PollVoter.poll_id).where(PollVoter.household == user.household)))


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


def _cleaned(question: str, background: str, options: list[str]) -> tuple[str, str, list[str]]:
    question = " ".join(question.split())
    if not question:
        raise PollError("Write the question.")
    if len(question) > MAX_QUESTION:
        raise PollError(f"Keep the question to {MAX_QUESTION} characters.")
    background = background.strip()
    if len(background) > MAX_BACKGROUND:
        raise PollError(f"Keep the background to {MAX_BACKGROUND:,} characters.")
    return question, background, clean_options(options)


def create(
    db: Session,
    *,
    author: User,
    question: str,
    background: str,
    options: list[str],
    closes_at: datetime,
) -> Poll:
    """A new draft: only the board sees it until it's published."""
    question, background, labels = _cleaned(question, background, options)
    poll = Poll(
        question=question,
        background=background,
        closes_at=closes_at,
        created_by_id=author.id,
        options=[PollOption(position=i, label=label) for i, label in enumerate(labels)],
    )
    db.add(poll)
    db.flush()
    return poll


def edit_draft(
    poll: Poll, *, question: str, background: str, options: list[str], closes_at: datetime
) -> None:
    """Change anything about a draft. Nobody has seen it or voted, so its answers are
    simply replaced."""
    if not is_draft(poll):
        raise PollError("Once a poll is published, only its closing time can change.")
    question, background, labels = _cleaned(question, background, options)
    poll.question = question
    poll.background = background
    poll.closes_at = closes_at
    poll.options = [PollOption(position=i, label=label) for i, label in enumerate(labels)]


def publish(db: Session, poll: Poll, *, now: datetime | None = None) -> None:
    """Open a draft to everyone who may vote. The caller then notifies them."""
    now = now or utcnow()
    if not is_draft(poll):
        raise PollError("This poll is already published.")
    if closes(poll) <= now:
        raise PollError("Its closing time has passed. Choose a new one, then publish it.")
    poll.published_at = now
    poll.eligible_count = households(db)


def change_close(poll: Poll, closes_at: datetime) -> datetime:
    """Move an open poll's closing time, later or earlier, as long as it stays in the
    future (parse_close checks that). Returns the time it replaced."""
    if is_draft(poll):
        raise PollError("This poll is a draft. Edit it instead.")
    if not is_open(poll):
        raise PollError("This poll has closed, so its closing time can't change.")
    before = closes(poll)
    poll.closes_at = closes_at
    return before


def delete_draft(db: Session, poll: Poll) -> None:
    if not is_draft(poll):
        raise PollError("Only a draft can be deleted. Close a published poll instead.")
    db.delete(poll)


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
    paragraphs = [p.strip() for p in poll.background.split("\n\n") if p.strip()]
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
            background=paragraphs,
            options=[o.label for o in poll.options],
            closes=close_words(poll),
            link=link,
            sender_name=sender.display_name,
        )
        sent += 1
    poll.emailed_count = sent
    return sent


def record_vote(db: Session, poll: Poll, option_id: int, user: User) -> None:
    """Count one household's vote. Raises PollError if the poll isn't open, the answer
    isn't one of its options, or this person's household has voted already. When two
    taps race, the unique voter row stops the second; its transaction is rolled back,
    count and all."""
    if is_draft(poll):
        raise PollError("This poll isn't open yet.")
    if not is_open(poll):
        raise PollError("This poll has closed.")
    if option_id not in {o.id for o in poll.options}:
        raise PollError("Choose one of the answers.")
    voted = "Your household has already voted in this poll."
    if has_voted(db, poll, user):
        raise PollError(voted)
    db.add(PollVoter(poll_id=poll.id, household=user.household))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise PollError(voted) from None
    db.execute(
        update(PollOption)
        .where(PollOption.id == option_id, PollOption.poll_id == poll.id)
        .values(votes=PollOption.votes + 1)
        .execution_options(synchronize_session=False)
    )


def close_now(poll: Poll) -> None:
    if is_draft(poll):
        raise PollError("This poll is a draft. Delete it instead.")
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
    """Open polls this person may vote in and their household hasn't: what the portal
    points them to."""
    if not has_perm(user, Perm.POLLS_VOTE):
        return []
    done = voted_in(db, user)
    now = utcnow()
    polls = db.scalars(select(Poll).where(Poll.closes_at > now).order_by(Poll.closes_at))
    return [p for p in polls if p.id not in done and is_open(p, now)]
