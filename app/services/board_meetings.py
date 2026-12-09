"""The board's own calendar, kept in step with the portal once a week.

A board connects the calendar its meetings are on by saving that calendar's private
address (BOARD_CALENDAR_URL, sealed; see app/services/calendar_feed.py). Every
BOARD_CALENDAR_SYNC_DAYS the portal reads it and reconciles what's there for the next
BOARD_CALENDAR_DAYS_AHEAD days with what it already knows:

- A meeting on the board's calendar that isn't on the portal yet is added, as a
  board-only meeting (a `board_meetings` row). That picks up a repeating series on the
  first read, and any extra meeting added later.
- One that moved is moved; one that was called off, or is gone from the calendar, is
  marked cancelled.
- One that is the same as a meeting already on the community calendar (an Event of a
  meeting kind, on the same day, starting within BOARD_CALENDAR_MATCH_MINUTES of it or
  overlapping it) is linked to that event instead of being listed a second time. The
  community calendar is never changed from here: owners see it, and only the board
  decides what goes on it. When the board's calendar drops a meeting that is on the
  community calendar, the board's page says so, for someone to call it off there.

Board-only meetings are kept apart from events on purpose. Everyone signed in reads the
events (the calendar page, Hunter, the newsletter), and nothing that reads them can
show a board-only meeting by mistake. Only `upcoming(..., board=True)` merges the two,
for the board's own eyes: its page, its duties emails and the note before each meeting
(app/services/meeting_briefs.py).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import BoardMeeting, Event, SyncState, as_utc
from app.services import calendar_feed
from app.services import events as event_service
from app.services.reservations import tz

log = logging.getLogger(__name__)

SOURCE = "board_calendar"
# Kinds of community-calendar event that are meetings of the board or the owners.
MEETING_KINDS = ("board_meeting", "annual_meeting")
PAST_SLACK = timedelta(hours=12)  # meetings earlier today are still today's
RETRY_AFTER = timedelta(days=1)  # after a failed read

Fetcher = Callable[[str], str]


def configured() -> bool:
    return bool(get_settings().board_calendar_url)


def calendar_label() -> str:
    """Where the connected calendar is, for the page: its host only, never the address."""
    url = get_settings().board_calendar_url
    return calendar_feed.address_label(url) if url else ""


def last_state(db: Session) -> SyncState | None:
    return db.scalar(select(SyncState).where(SyncState.source == SOURCE))


def due(db: Session, now: datetime | None = None) -> bool:
    """Whether the weekly read is due (BOARD_CALENDAR_SYNC_DAYS since the last try)."""
    if not configured():
        return False
    state = last_state(db)
    started = as_utc(state.last_started_at) if state else None
    if started is None:
        return True
    now = now or utcnow()
    slack = timedelta(minutes=30)  # an hourly pass that runs a little early still counts
    if state.last_error:  # try again the next day, not the next week
        return now - started >= RETRY_AFTER - slack
    last = as_utc(state.last_finished_at) or started
    return now - last >= timedelta(days=get_settings().board_calendar_sync_days) - slack


@dataclass
class SyncResult:
    read: int = 0  # meetings on the board's calendar in the window
    added: int = 0
    moved: int = 0
    cancelled: int = 0
    linked: int = 0  # the same as a meeting on the community calendar


# --- Matching a meeting to the community calendar ----------------------------------------


@dataclass(frozen=True)
class _Slot:
    event_id: int
    starts_at: datetime
    ends_at: datetime


def _event_end(event: Event, start: datetime) -> datetime:
    if event.end_time is None:
        return start + timedelta(hours=1)
    end = datetime.combine(start.date(), event.end_time, start.tzinfo)
    return end if end > start else start + timedelta(hours=1)


def _event_slots(db: Session, start: date, end: date) -> dict[date, list[_Slot]]:
    """The community calendar's meetings in a window, by local date."""
    zone = tz()
    out: dict[date, list[_Slot]] = {}
    for e in db.scalars(select(Event).where(Event.kind.in_(MEETING_KINDS))):
        for day in event_service.occurrences(e, start, end):
            at = datetime.combine(day, e.start_time, zone)
            out.setdefault(day, []).append(_Slot(e.id, at, _event_end(e, at)))
    return out


def _gap(a: tuple[datetime, datetime], b: tuple[datetime, datetime]) -> timedelta:
    """Time between two meetings; zero when they touch or overlap."""
    return max(timedelta(0), max(a[0], b[0]) - min(a[1], b[1]))


def match(slots: dict[date, list[_Slot]], starts_at: datetime, ends_at: datetime) -> int | None:
    """The community-calendar meeting this one is the same as, if any: the same local
    day, and starting within BOARD_CALENDAR_MATCH_MINUTES of it or overlapping it."""
    zone = tz()
    start, end = starts_at.astimezone(zone), ends_at.astimezone(zone)
    within = timedelta(minutes=get_settings().board_calendar_match_minutes)
    best: tuple[timedelta, int] | None = None
    for slot in slots.get(start.date(), []):
        gap = _gap((start, end), (slot.starts_at, slot.ends_at))
        apart = abs(slot.starts_at - start)
        if gap == timedelta(0) or apart <= within:
            if best is None or apart < best[0]:
                best = (apart, slot.event_id)
    return best[1] if best else None


# --- Reading the board's calendar --------------------------------------------------------


def _claim(db: Session, now: datetime) -> SyncState:
    state = last_state(db)
    if state is None:
        state = SyncState(source=SOURCE, last_summary={})
        db.add(state)
    state.last_started_at = now
    db.commit()
    return state


def sync(db: Session, *, now: datetime | None = None, fetcher: Fetcher | None = None) -> SyncResult:
    """Read the board's calendar and reconcile it with the portal. Raises
    CalendarFeedError when it isn't connected or can't be read; the error is kept for
    the board's page either way."""
    s = get_settings()
    now = (now or utcnow()).astimezone(UTC)
    if not s.board_calendar_url:
        raise calendar_feed.CalendarFeedError("no calendar is connected")
    state = _claim(db, now)
    try:
        text = (fetcher or calendar_feed.fetch)(s.board_calendar_url)
        result = _reconcile(db, text, now)
    except Exception as exc:
        db.rollback()
        state = last_state(db)
        if state is not None:
            state.last_error = str(exc)[:500]
            db.commit()
        raise
    state.last_finished_at = now  # the clock the read was run on, so tests can set it
    state.last_summary = asdict(result)
    state.last_error = ""
    db.commit()
    return result


def _reconcile(db: Session, text: str, now: datetime) -> SyncResult:
    s = get_settings()
    start = now - PAST_SLACK
    end = now + timedelta(days=s.board_calendar_days_ahead)
    found = calendar_feed.occurrences(text, start, end, zone=s.hoa_timezone)
    zone = tz()
    slots = _event_slots(
        db, start.astimezone(zone).date(), end.astimezone(zone).date() + timedelta(days=1)
    )
    keys = {o.key for o in found}
    rows = {
        m.key: m
        for m in db.scalars(
            select(BoardMeeting).where(
                or_(BoardMeeting.starts_at >= start, BoardMeeting.key.in_(sorted(keys) or [""]))
            )
        )
    }
    result = SyncResult(read=len(found))
    stamp = utcnow()
    for o in found:
        event_id = match(slots, o.starts_at, o.ends_at)
        row = rows.get(o.key)
        if row is None:
            row = BoardMeeting(key=o.key, first_seen_at=stamp)
            db.add(row)
            rows[o.key] = row
            result.added += 1
        elif row.status == "cancelled" or as_utc(row.starts_at) != o.starts_at:
            result.moved += 1
        row.title = o.title[:200]
        row.starts_at, row.ends_at = o.starts_at, o.ends_at
        row.location, row.online_link = o.location[:200], o.online_link[:500]
        row.status, row.event_id, row.synced_at = "scheduled", event_id, stamp
        if event_id is not None:
            result.linked += 1
    for row in rows.values():
        ahead = start <= as_utc(row.starts_at) <= end
        if ahead and row.key not in keys and row.status != "cancelled":
            row.status, row.synced_at = "cancelled", stamp
            result.cancelled += 1
    try:
        db.flush()
    except IntegrityError:  # another read added the same meeting at the same moment
        db.rollback()
        raise calendar_feed.CalendarFeedError("another read was running; try again") from None
    log.info("board calendar: %s", asdict(result))
    return result


def sync_if_due(db: Session, *, now: datetime | None = None) -> SyncResult | None:
    if not due(db, now):
        return None
    return sync(db, now=now)


# --- What's coming up --------------------------------------------------------------------


@dataclass(frozen=True)
class Upcoming:
    """A meeting or event coming up, for the board's page and emails. Times are local."""

    key: str  # "event:<id>:<YYYY-MM-DD>" or "feed:<key>": stable for one meeting
    title: str
    starts_at: datetime
    ends_at: datetime | None
    location: str
    online_link: str
    kind: str  # an Event kind, or "board_meeting" for one from the board's calendar
    board_only: bool  # from the board's own calendar, not on the community calendar
    is_meeting: bool
    event_id: int | None = None
    note: str = ""  # for the board: what the board's calendar says that differs

    @property
    def day(self) -> date:
        return self.starts_at.date()


def event_key(event_id: int, day: date) -> str:
    return f"event:{event_id}:{day.isoformat()}"


def upcoming(db: Session, start: date, days: int, *, board: bool) -> list[Upcoming]:
    """Meetings and events from `start` through `days` days on. Everyone gets the
    community calendar; with `board`, the board's own meetings too, and a note where the
    board's calendar no longer has a meeting the community calendar shows."""
    zone = tz()
    end = start + timedelta(days=days)
    dropped: set[str] = set()
    out: list[Upcoming] = []
    if board:
        lo = datetime.combine(start, time.min, zone).astimezone(UTC)
        hi = datetime.combine(end, time.max, zone).astimezone(UTC)
        for m in db.scalars(
            select(BoardMeeting).where(BoardMeeting.starts_at >= lo, BoardMeeting.starts_at <= hi)
        ):
            at = as_utc(m.starts_at).astimezone(zone)
            if m.event_id is not None:
                if m.status == "cancelled":
                    dropped.add(event_key(m.event_id, at.date()))
                continue
            if m.status != "scheduled":
                continue
            out.append(
                Upcoming(
                    key=f"feed:{m.key}",
                    title=m.title,
                    starts_at=at,
                    ends_at=as_utc(m.ends_at).astimezone(zone),
                    location=m.location,
                    online_link=m.online_link,
                    kind="board_meeting",
                    board_only=True,
                    is_meeting=True,
                )
            )
    for u in event_service.upcoming(db, start, days=days):
        e = u.event
        at = datetime.combine(u.day, e.start_time, zone)
        key = event_key(e.id, u.day)
        out.append(
            Upcoming(
                key=key,
                title=e.title,
                starts_at=at,
                ends_at=_event_end(e, at) if e.end_time else None,
                location=e.location or "",
                online_link=e.online_link or "",
                kind=e.kind,
                board_only=False,
                is_meeting=e.kind in MEETING_KINDS,
                event_id=e.id,
                note=(
                    "No longer on the board's calendar: if it's off, call off this date "
                    "on the calendar page."
                    if key in dropped
                    else ""
                ),
            )
        )
    return sorted(out, key=lambda u: (u.starts_at, u.title.lower()))


def cancelled_ahead(db: Session, now: datetime | None = None) -> list[BoardMeeting]:
    """Board-only meetings still ahead that the board's calendar called off."""
    now = (now or utcnow()).astimezone(UTC)
    return list(
        db.scalars(
            select(BoardMeeting)
            .where(
                BoardMeeting.status == "cancelled",
                BoardMeeting.event_id.is_(None),
                BoardMeeting.starts_at >= now,
            )
            .order_by(BoardMeeting.starts_at)
        )
    )
