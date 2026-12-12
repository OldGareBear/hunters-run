"""The home page's read use case: what a person sees first when they sign in.

One call gathers what's coming up and what's waiting for this person, each part chosen
by the same permissions as the page it comes from, so a widget never shows more than
that page would:

- Everyone: a box to ask Hunter (with their recent questions), the meetings and events
  coming up, polls waiting for their household's vote, poll results that just came in,
  and the newest documents shared with them (not the board's email).
- Anyone who books amenities: their household's bookings.
- Whoever approves bookings: the requests waiting for a decision.
- Whoever keeps the duty calendar (board, management): overdue duties and the ones due
  soon, which of them are theirs, and how many action items wait to be sorted.
- The board: its own meetings from the board's calendar beside the community's, and
  what Hunter has prepared for a duty that's waiting for someone to look at it.

A part this person may not see is None (a client leaves the widget out); a part they
may see that has nothing in it is empty (a client says so). Everything returned is a
frozen view, so the web page, a phone app or an MCP tool can draw the same thing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import HeadStart, HeadStartItem, as_utc
from app.permissions import Perm, has_perm
from app.services import board_meetings as meetings_svc
from app.services import chat as chat_svc
from app.services import chat_limits, duty_suggestions, email_index
from app.services import documents as doc_svc
from app.services import duties as duty_svc
from app.services import reservations as booking_svc
from app.services import setup as setup_svc
from app.services.reservations import tz
from app.usecases import polls as poll_uc
from app.usecases.base import Actor
from app.usecases.reservations import Booking

# How far ahead each part looks, and how many lines it shows before "and N more".
EVENT_DAYS = 30
EVENTS_SHOWN = 6
DUTY_DAYS = 14
DUTIES_SHOWN = 8
BOOKINGS_SHOWN = 5
REQUESTS_SHOWN = 5
DOCUMENTS_SHOWN = 5
CHATS_SHOWN = 3
RESULTS_DAYS = 14

# --- What callers get back ---------------------------------------------------------------


@dataclass(frozen=True)
class ChatLink:
    """One of this person's own questions to Hunter, to pick up again."""

    id: int
    title: str
    updated_at: datetime  # local


@dataclass(frozen=True)
class HunterBox:
    blocked_reason: str  # why Hunter can't take a question now ("" when it can)
    recent: tuple[ChatLink, ...]


@dataclass(frozen=True)
class Happening:
    """A meeting or event coming up. Times are local."""

    title: str
    starts_at: datetime
    ends_at: datetime | None
    location: str
    online_link: str
    kind: str  # an event kind, or "board_meeting" from the board's own calendar
    is_meeting: bool
    board_only: bool  # from the board's calendar: only the board sees it
    event_id: int | None  # on the community calendar (None for a board-only meeting)
    note: str  # for the board: where the board's calendar disagrees


@dataclass(frozen=True)
class DutyLine:
    duty_id: int
    title: str
    due: date
    overdue: bool
    hard_deadline: bool  # a legal or contract date, not a target
    owners: tuple[str, ...]  # who it's assigned to, as names or groups
    yours: bool  # assigned to this person, their group or an office they hold


@dataclass(frozen=True)
class DutyList:
    overdue: tuple[DutyLine, ...]  # the first DUTIES_SHOWN, oldest first
    due_soon: tuple[DutyLine, ...]  # due in the next `days` days, soonest first
    overdue_total: int
    due_soon_total: int
    yours_total: int  # overdue or due soon, and theirs
    days: int
    action_items: int  # found in minutes or email, waiting to be added or rejected


@dataclass(frozen=True)
class Prepared:
    """A duty Hunter has prepared, with things proposed that nobody has looked at."""

    duty_id: int
    duty_title: str
    due: date
    waiting: int  # proposed items not yet sent, kept or set aside


@dataclass(frozen=True)
class DocLink:
    id: int
    title: str
    added_at: datetime  # local


@dataclass(frozen=True)
class Dashboard:
    name: str
    today: date
    timezone: str
    needs_setup: bool  # a new portal whose setup questions aren't answered yet
    hunter: HunterBox | None
    coming_up: tuple[Happening, ...]
    coming_up_total: int
    polls_to_vote: tuple[poll_uc.PollSummary, ...]
    poll_results: tuple[poll_uc.PollSummary, ...]  # closed in the last RESULTS_DAYS days
    bookings: tuple[Booking, ...] | None
    bookings_total: int
    booking_requests: tuple[Booking, ...] | None
    booking_requests_total: int
    duties: DutyList | None
    prepared: tuple[Prepared, ...] | None
    new_documents: tuple[DocLink, ...]


# --- The parts ---------------------------------------------------------------------------


def _local(dt: datetime) -> datetime:
    return as_utc(dt).astimezone(tz())


def _hunter(db: Session, actor: Actor) -> HunterBox | None:
    user = actor.user
    if not has_perm(user, Perm.CHAT):
        return None
    return HunterBox(
        blocked_reason=chat_limits.status(db, user).blocked_reason,
        recent=tuple(
            ChatLink(c.id, c.title, _local(c.updated_at))
            for c in chat_svc.recent(db, user, CHATS_SHOWN)
        ),
    )


def _coming_up(db: Session, actor: Actor, today: date) -> list[Happening]:
    board = has_perm(actor.user, Perm.BOARD_CALENDAR)
    return [
        Happening(
            title=u.title,
            starts_at=u.starts_at,
            ends_at=u.ends_at,
            location=u.location,
            online_link=u.online_link,
            kind=u.kind,
            is_meeting=u.is_meeting,
            board_only=u.board_only,
            event_id=u.event_id,
            note=u.note,
        )
        for u in meetings_svc.upcoming(db, today, EVENT_DAYS, board=board)
    ]


def _duties(db: Session, actor: Actor, today: date) -> DutyList | None:
    user = actor.user
    if not has_perm(user, Perm.DUTIES_MANAGE):
        return None
    names = duty_svc.assignee_choices(db).names()
    lines = [
        DutyLine(
            duty_id=u.duty.id,
            title=u.duty.title,
            due=u.due,
            overdue=u.overdue,
            hard_deadline=u.duty.hard_deadline,
            owners=tuple(duty_svc.owner_label(o, names) for o in u.duty.owners or []),
            yours=duty_svc.is_for(u.duty.owners, user),
        )
        for u in duty_svc.upcoming(db, today, days=DUTY_DAYS)
    ]
    overdue = [d for d in lines if d.overdue]
    soon = [d for d in lines if not d.overdue]
    items = duty_suggestions.open_for(db, user)
    return DutyList(
        overdue=tuple(overdue[:DUTIES_SHOWN]),
        due_soon=tuple(soon[:DUTIES_SHOWN]),
        overdue_total=len(overdue),
        due_soon_total=len(soon),
        yours_total=sum(1 for d in lines if d.yours),
        days=DUTY_DAYS,
        action_items=sum(1 for s in items if duty_suggestions.is_action_item(s)),
    )


def _prepared(db: Session, actor: Actor) -> tuple[Prepared, ...] | None:
    if not has_perm(actor.user, Perm.HEAD_STARTS):
        return None
    waiting = (
        select(HeadStartItem.head_start_id, func.count().label("n"))
        .where(HeadStartItem.status == "proposed")
        .group_by(HeadStartItem.head_start_id)
        .subquery()
    )
    rows = db.execute(
        select(HeadStart, waiting.c.n)
        .join(waiting, waiting.c.head_start_id == HeadStart.id)
        .where(HeadStart.status == "ready")
        .order_by(HeadStart.due, HeadStart.id)
    )
    return tuple(
        Prepared(duty_id=h.duty_id, duty_title=h.duty.title, due=h.due, waiting=int(n))
        for h, n in rows
    )


def _bookings(db: Session, actor: Actor, now: datetime) -> list[Booking] | None:
    if not has_perm(actor.user, Perm.RESERVATIONS_BOOK):
        return None
    return [Booking.of(r) for r in booking_svc.upcoming_for(db, actor.user, now)]


def _requests(db: Session, actor: Actor) -> list[Booking] | None:
    if not has_perm(actor.user, Perm.RESERVATIONS_MANAGE):
        return None
    return [Booking.of(r) for r in booking_svc.pending_requests(db)]


def _documents(db: Session, actor: Actor) -> tuple[DocLink, ...]:
    # The board's email stays out: it's for Hunter and the automations to read, and a
    # home page that showed each new email would make people watch it like an inbox.
    shown = doc_svc.list_visible(
        db, actor.user, limit=DOCUMENTS_SHOWN, leave_out=(email_index.SOURCE,)
    )
    return tuple(DocLink(d.id, d.title, _local(d.created_at)) for d in shown)


def _polls(
    db: Session, actor: Actor, now: datetime
) -> tuple[tuple[poll_uc.PollSummary, ...], tuple[poll_uc.PollSummary, ...]]:
    to_vote = poll_uc.waiting_for_me(db, actor)
    since = now - timedelta(days=RESULTS_DAYS)
    results = tuple(
        p
        for p in poll_uc.list_polls(db, actor)
        if not p.is_draft and not p.is_open and since <= as_utc(p.closes_at) <= now
    )
    return to_vote, results


# --- The use case ------------------------------------------------------------------------


def home(db: Session, actor: Actor, *, now: datetime | None = None) -> Dashboard:
    """Everything on this person's home page. Anyone signed in may see their own."""
    now = as_utc(now) if now else datetime.now(UTC)
    today = now.astimezone(tz()).date()
    user = actor.user
    happenings = _coming_up(db, actor, today)
    bookings = _bookings(db, actor, now)
    requests = _requests(db, actor)
    to_vote, results = _polls(db, actor, now)
    return Dashboard(
        name=user.display_name,
        today=today,
        timezone=get_settings().hoa_timezone,
        needs_setup=setup_svc.needs_setup(db, user),
        hunter=_hunter(db, actor),
        coming_up=tuple(happenings[:EVENTS_SHOWN]),
        coming_up_total=len(happenings),
        polls_to_vote=to_vote,
        poll_results=results,
        bookings=None if bookings is None else tuple(bookings[:BOOKINGS_SHOWN]),
        bookings_total=len(bookings or ()),
        booking_requests=None if requests is None else tuple(requests[:REQUESTS_SHOWN]),
        booking_requests_total=len(requests or ()),
        duties=_duties(db, actor, today),
        prepared=_prepared(db, actor),
        new_documents=_documents(db, actor),
    )
