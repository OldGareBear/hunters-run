"""What a scheduled automation may read: a fixed list of the portal's own records, each
read only as far as the people it reaches may see.

An automation names sources by key (`READS`); it never names a table, a query or a
document of its own. Each reader turns records into `Source`s, short text with a key
("r1", "r2", ...) the assistant cites, so every line it writes, and every todo it
suggests, can be checked against what it read.

Who may see what is decided here, in code, by the role the automation reads as
(`role_for`): the board's reads see what the board sees; anything that also reaches
management reads only what management may see, so nothing board-only reaches management
through an automation. Owners aren't a group an automation reaches yet.

Who it reaches: the board, management, or whoever holds a board office ("office:treasurer",
app/services/offices.py), who are board members and read as the board.

Some reads are worked out by the portal rather than read off a record (the finance
calculations, app/services/finances/sources.py). Each such source is `calculated`: every
amount a line of the email states must be one the source holds, and the source's table
goes in the email as worked out.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Duty, DutySuggestion, Poll, as_utc
from app.permissions import Role
from app.services import board_meetings, inbound_email, management
from app.services import weekly_review as review
from app.services.duties import marked, open_dates, overdue_dates
from app.services.finances import sources as finance
from app.services.reservations import tz

BOARD, MANAGEMENT = "board", "management"
GROUPS = (BOARD, MANAGEMENT)
OFFICE = "office:"  # a recipient "office:<key>": whoever holds that board office

CALENDAR_TODOS = "calendar_todos"
INFERRED_TODOS = "inferred_todos"
DOCUMENTS = "documents"
INBOX = "inbox"
MEETINGS = "meetings"
POLLS = "polls"

# key: (what it reads, in plain words for the card)
READS: dict[str, str] = {
    CALENDAR_TODOS: "duties due or overdue on the calendar",
    INFERRED_TODOS: "open inferred todos",
    DOCUMENTS: "recent minutes and documents",
    INBOX: "recent email in the board's inbox",
    MEETINGS: "upcoming meetings and events",
    POLLS: "polls and their results",
    **finance.READS,
}
BOARD_ONLY = tuple(finance.READS)  # never read for an automation that reaches management
FINDINGS = tuple(finance.READS)  # what raises findings, for a report to keep

LOOKAHEAD_DAYS = 14
MAX_SOURCE_CHARS = 6_000
MAX_DUTY_ROWS = 60


@dataclass
class Source:
    key: str
    kind: str  # one of READS
    title: str
    text: str
    when: datetime | None = None
    doc_id: int | None = None
    email_id: int | None = None
    suggestion_id: int | None = None
    calculated: bool = False  # worked out by the portal: amounts in the email are checked
    table: dict | None = None  # {"title", "headers", "rows"}: shown in the email as is
    # What code found in it ({id, level, title, detail, explanation?}): a report's findings.
    findings: list[dict] = field(default_factory=list)


@dataclass
class Reading:
    role: Role
    sources: list[Source] = field(default_factory=list)

    def by_key(self) -> dict[str, Source]:
        return {s.key: s for s in self.sources}


def role_for(recipients: list[str]) -> Role:
    """The narrowest role the automation reaches: management's, when it reaches management.
    An office's holders are board members, so an automation for an office reads as the board."""
    return Role.MANAGEMENT if MANAGEMENT in recipients else Role.BOARD


def is_office(recipient: str) -> bool:
    return recipient.startswith(OFFICE) and len(recipient) > len(OFFICE)


def needs_reports(reads: list[str]) -> bool:
    return bool(set(reads) & set(finance.READS))


def _management_owned(duty: Duty, mgmt: set[str]) -> bool:
    for hint in duty.owners or []:
        if hint == Role.MANAGEMENT.value or hint.lower() in mgmt:
            return True
    return False


def _calendar_todos(db: Session, role: Role, now: datetime) -> list[tuple[str, str]]:
    today = now.date()
    done = marked(db)
    start, end = today + timedelta(days=1), today + timedelta(days=LOOKAHEAD_DAYS)
    rows: list[tuple[date, str]] = []
    mgmt = management.address_set(db) if role == Role.MANAGEMENT else set()
    for duty in db.scalars(select(Duty).order_by(Duty.id)):
        if role == Role.MANAGEMENT and not _management_owned(duty, mgmt):
            continue
        mine = done.get(duty.id, {})
        for due in overdue_dates(duty, mine, today):
            rows.append((due, f"OVERDUE since {review._due_text(due)}: {duty.title}"))
        for due in open_dates(duty, mine, start, end, today):
            rows.append((due, f"Due {review._due_text(due)}: {duty.title}"))
    rows.sort()
    lines = [line for _, line in rows[:MAX_DUTY_ROWS]]
    if not lines:
        return []
    return [("Duties on the calendar", "\n".join(lines))]


def _inferred(db: Session, role: Role) -> list[Source]:
    out = []
    for row in db.scalars(
        select(DutySuggestion)
        .where(DutySuggestion.status == "open")
        .order_by(DutySuggestion.due, DutySuggestion.id)
    ):
        if not review._audience_may_see(db, role, row):
            continue
        text = f"{row.title}. Due {review._due_text(row.due)}. {row.details}".strip()
        if row.why:
            text += f" ({row.why})"
        out.append(Source("", INFERRED_TODOS, row.title, text[:1000], suggestion_id=row.id))
    return out[: review.MAX_SUGGESTED]


def _meetings(db: Session, role: Role, now: datetime) -> list[Source]:
    out = []
    for m in board_meetings.upcoming(db, now.date(), 30, board=role != Role.MANAGEMENT):
        when = f"{m.starts_at:%A, %B} {m.starts_at.day} at {m.starts_at:%-I:%M %p}"
        text = f"{m.title}, {when}" + (f", {m.location}" if m.location else "")
        if m.note:
            text += f". {m.note}"
        out.append(Source("", MEETINGS, m.title, text, when=m.starts_at))
    return out[:20]


def _polls(db: Session, role: Role, now: datetime) -> list[Source]:
    out = []
    for poll in db.scalars(select(Poll).order_by(Poll.created_at.desc()).limit(10)):
        if poll.published_at is None and role == Role.MANAGEMENT:
            continue  # a draft is the board's alone
        closes = as_utc(poll.closes_at).astimezone(tz())
        state = (
            "a draft, not published"
            if poll.published_at is None
            else ("closed" if closes <= now else "open")
        )
        counts = ", ".join(f"{o.label}: {o.votes}" for o in poll.options)
        text = f"{poll.question} ({state}, closes {closes:%B} {closes.day}). Votes: {counts}."
        out.append(Source("", POLLS, poll.question[:200], text[:1500]))
    return out


def read(
    db: Session, reads: list[str], recipients: list[str], now: datetime | None = None
) -> Reading:
    """Everything the automation reads, as the people it reaches may see it, keyed r1, r2..."""
    now = (now or datetime.now(tz())).astimezone(tz())
    role = role_for(recipients)
    sources: list[Source] = []
    if CALENDAR_TODOS in reads:
        for title, text in _calendar_todos(db, role, now):
            sources.append(Source("", CALENDAR_TODOS, title, text))
    if INFERRED_TODOS in reads:
        sources += _inferred(db, role)
    if DOCUMENTS in reads:
        for d in review._docs(db, role, now):
            title = f"Minutes: {d.title}" if d.minutes else d.title
            sources.append(
                Source("", DOCUMENTS, title, d.text[:MAX_SOURCE_CHARS], when=d.updated,
                       doc_id=d.doc.id if d.doc else None)
            )  # fmt: skip
    if INBOX in reads and get_settings().email_kept:
        since = now - timedelta(days=get_settings().weekly_review_document_days)
        for e in inbound_email.recent(db, role.value, since, members_only=False)[:30]:
            sources.append(
                Source(
                    "", INBOX, e.subject or "(no subject)",
                    f"From {e.from_name or e.from_email}.\n{e.body[:MAX_SOURCE_CHARS]}",
                    when=as_utc(e.sent_at or e.received_at), email_id=e.id,
                )
            )  # fmt: skip
    if MEETINGS in reads:
        sources += _meetings(db, role, now)
    if POLLS in reads:
        sources += _polls(db, role, now)
    if role == Role.BOARD and needs_reports(reads):
        for r in finance.reads(db, reads):
            sources.append(
                Source(
                    "",
                    r.key,
                    r.title,
                    r.text,
                    calculated=r.calculated,
                    table=r.table,
                    findings=list(r.findings),
                )  # fmt: skip
            )
    for i, s in enumerate(sources, start=1):
        s.key = f"r{i}"
    return Reading(role, sources)
