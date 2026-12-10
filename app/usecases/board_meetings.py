"""Use cases for the board's own calendar and the note before each meeting.

The board connects the calendar its meetings are on by saving its private calendar
address; the portal reads it once a week (app/services/board_meetings.py) and sends every
board member the same note before each meeting (app/services/meeting_briefs.py). Board
only, through Perm.BOARD_CALENDAR.

The calendar address is a secret: it's sealed with the community's other secrets, never
shown again once saved, and never written to the audit log. The page shows only where
it is (calendar.google.com, say).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app import communities
from app.audit import audit
from app.config import get_settings
from app.models import BoardMeeting, SyncState, as_utc
from app.permissions import Perm
from app.services import board_meetings as svc
from app.services import calendar_feed, meeting_briefs
from app.services.reservations import tz
from app.tenancy import require_community
from app.usecases.base import Actor, Done, UseCaseError

DAYS_SHOWN = 120

NO_KEY = (
    "Not saved: this portal can't keep the address sealed yet. Whoever runs the portal "
    "needs to add SECRETS_ENCRYPTION_KEY to its settings first (the deploy guide's step "
    "on a board's calendar says how)."
)


@dataclass(frozen=True)
class MeetingView:
    title: str
    day: date
    starts_at: datetime  # local
    ends_at: datetime | None
    location: str
    online_link: str
    kind: str
    board_only: bool  # from the board's calendar: not on the community calendar
    note: str  # what the board's calendar says that differs from the community calendar
    event_id: int | None


@dataclass(frozen=True)
class CancelledView:
    title: str
    starts_at: datetime  # local


@dataclass(frozen=True)
class CalendarStatus:
    connected: bool
    can_save: bool  # the deployment can seal the address (SECRETS_ENCRYPTION_KEY is set)
    where: str  # the calendar's host, never its address
    last_read_at: datetime | None
    last_error: str
    read: int
    added: int
    moved: int
    cancelled: int
    linked: int


@dataclass(frozen=True)
class BriefView:
    meeting: str
    starts_at: datetime  # local
    status: str  # sent, covered (a note before an earlier meeting covered it), failed
    mode: str  # model or plain
    emails: int
    items: int
    finished_at: datetime | None
    note: str


@dataclass(frozen=True)
class NotePreview:
    """What a preview of the note before the next meeting sent, and to whom. It holds
    counts only: what homeowners wrote stays in the email."""

    meeting: str
    starts_at: datetime  # local
    mode: str  # model (the assistant summarized the email) or plain
    since: datetime  # local: the email it covers starts here
    open_items: int
    answered_items: int
    note: str
    sent_to: str
    board_recipients: int  # how many get the real note before the meeting


@dataclass(frozen=True)
class BoardCalendarPage:
    calendar: CalendarStatus
    meetings: tuple[MeetingView, ...]
    cancelled: tuple[CancelledView, ...]
    briefs: tuple[BriefView, ...]
    briefs_on: bool
    minutes_before: int
    sync_days: int


def _status(db: Session) -> CalendarStatus:
    state = svc.last_state(db)
    summary = (state.last_summary if state else None) or {}
    return CalendarStatus(
        connected=svc.configured(),
        can_save=communities.can_keep_secrets(),
        where=svc.calendar_label(),
        last_read_at=as_utc(state.last_finished_at).astimezone(tz())
        if state and state.last_finished_at
        else None,
        last_error=(state.last_error if state else "") or "",
        **{k: int(summary.get(k, 0)) for k in ("read", "added", "moved", "cancelled", "linked")},
    )


def page(db: Session, actor: Actor, *, today: date | None = None) -> BoardCalendarPage:
    """The board's meetings coming up, the calendar they come from, and recent notes."""
    actor.require(Perm.BOARD_CALENDAR)
    s = get_settings()
    zone = tz()
    today = today or datetime.now(zone).date()
    meetings = tuple(
        MeetingView(
            title=m.title,
            day=m.day,
            starts_at=m.starts_at,
            ends_at=m.ends_at,
            location=m.location,
            online_link=m.online_link,
            kind=m.kind,
            board_only=m.board_only,
            note=m.note,
            event_id=m.event_id,
        )
        for m in svc.upcoming(db, today, DAYS_SHOWN, board=True)
        if m.is_meeting
    )
    cancelled = tuple(
        CancelledView(m.title, as_utc(m.starts_at).astimezone(zone))
        for m in svc.cancelled_ahead(db)
    )
    briefs = tuple(
        BriefView(
            meeting=b.title,
            starts_at=as_utc(b.starts_at).astimezone(zone),
            status=b.status,
            mode=b.mode,
            emails=b.emails,
            items=b.items,
            finished_at=as_utc(b.finished_at).astimezone(zone) if b.finished_at else None,
            note=b.note,
        )
        for b in meeting_briefs.recent(db)
    )
    return BoardCalendarPage(
        calendar=_status(db),
        meetings=meetings,
        cancelled=cancelled,
        briefs=briefs,
        briefs_on=s.meeting_brief_enabled,
        minutes_before=s.meeting_brief_minutes_before,
        sync_days=s.board_calendar_sync_days,
    )


def _sync_message(r: svc.SyncResult) -> str:
    parts = [f"{r.read} meeting{'s' if r.read != 1 else ''} on it in the next {_days_ahead()} days"]
    if r.added:
        parts.append(f"{r.added} added")
    if r.moved:
        parts.append(f"{r.moved} moved")
    if r.cancelled:
        parts.append(f"{r.cancelled} called off")
    if r.linked:
        parts.append(f"{r.linked} already on the community calendar")
    return "Read the board's calendar: " + ", ".join(parts) + "."


def _days_ahead() -> int:
    return get_settings().board_calendar_days_ahead


def connect(db: Session, actor: Actor, *, address: str, now: datetime | None = None) -> Done:
    """Save the board calendar's private address, after reading it once to check it's
    a calendar, and read its meetings in."""
    actor.require(Perm.BOARD_CALENDAR)
    if not communities.can_keep_secrets():
        raise UseCaseError(NO_KEY, code="secrets_unavailable")
    try:
        url = calendar_feed.clean_address(address)
        text = calendar_feed.fetch(url)
        calendar_feed.parse(text)  # it reads as a calendar
    except calendar_feed.CalendarFeedError as exc:
        raise UseCaseError(f"Not saved: {exc}", code="calendar_unreadable") from exc
    cid = require_community()
    communities.set_secret(db, cid, "board_calendar_url", url)
    audit(
        db,
        "board_calendar.connected",
        actor=actor.user,
        ip=actor.ip,
        where=calendar_feed.address_label(url),
    )
    db.commit()
    communities.clear_cache()
    try:
        result = svc.sync(db, now=now, fetcher=lambda _url: text)
    except calendar_feed.CalendarFeedError as exc:
        return Done(f"Saved the calendar, but reading its meetings didn't work: {exc}.")
    return Done("Saved the calendar. " + _sync_message(result))


def disconnect(db: Session, actor: Actor) -> Done:
    """Forget the calendar's address and the meetings read from it."""
    actor.require(Perm.BOARD_CALENDAR)
    if not svc.configured():
        raise UseCaseError("No calendar is connected.", code="not_connected")
    communities.set_secret(db, require_community(), "board_calendar_url", "")
    db.execute(delete(BoardMeeting))
    db.execute(delete(SyncState).where(SyncState.source == svc.SOURCE))
    audit(db, "board_calendar.disconnected", actor=actor.user, ip=actor.ip)
    db.commit()
    communities.clear_cache()
    return Done("Disconnected the board's calendar and removed the meetings read from it.")


def sync_now(db: Session, actor: Actor, *, now: datetime | None = None) -> Done:
    actor.require(Perm.BOARD_CALENDAR)
    if not svc.configured():
        raise UseCaseError("Connect the board's calendar first.", code="not_connected")
    try:
        result = svc.sync(db, now=now)
    except calendar_feed.CalendarFeedError as exc:
        raise UseCaseError(
            f"The board's calendar couldn't be read: {exc}.", code="calendar_unreadable"
        ) from exc
    audit(
        db,
        "board_calendar.read",
        actor=actor.user,
        ip=actor.ip,
        added=result.added,
        moved=result.moved,
        cancelled=result.cancelled,
    )
    db.commit()
    return Done(_sync_message(result))


def email_me_a_sample(db: Session, actor: Actor) -> Done:
    """Email the person a sample of the note before a meeting, with made-up items.
    No email is read and nobody else gets anything."""
    actor.require(Perm.BOARD_CALENDAR)
    meeting_briefs.send_sample(db, actor.user)
    audit(db, "meeting_brief.sample_sent", actor=actor.user, ip=actor.ip)
    db.commit()
    return Done(f"Sent a sample to {actor.user.email}. It has made-up items only.")


def preview_next_note(db: Session, actor: Actor, *, now: datetime | None = None) -> NotePreview:
    """Email the person, and no one else, the note before the next board meeting as it
    would read if it went now, from the board's real email. Nothing is recorded as sent,
    so the real note still goes to every board member before the meeting."""
    actor.require(Perm.BOARD_CALENDAR)
    if not get_settings().email_kept:
        raise UseCaseError(
            "The board's email isn't kept on this portal, so there's nothing to preview."
        )
    p = meeting_briefs.send_preview(db, actor.user, now=now)
    if p is None:
        raise UseCaseError("No board meeting is coming up in the next two months.")
    zone = tz()
    audit(db, "meeting_brief.previewed", actor=actor.user, ip=actor.ip, meeting=p.meeting,
          mode=p.mode, items=p.open_items + p.answered_items)  # fmt: skip
    db.commit()
    return NotePreview(
        meeting=p.meeting,
        starts_at=p.starts_at.astimezone(zone),
        mode=p.mode,
        since=p.since.astimezone(zone),
        open_items=p.open_items,
        answered_items=p.answered_items,
        note=p.note,
        sent_to=p.sent_to,
        board_recipients=p.board_recipients,
    )


def email_me_a_preview(db: Session, actor: Actor, *, now: datetime | None = None) -> Done:
    p = preview_next_note(db, actor, now=now)
    when = f"{p.starts_at:%b} {p.starts_at.day}"
    return Done(
        f"Sent {p.sent_to} the note before {p.meeting} ({when}) as it would read now. "
        "No one else got it, and the real note still goes before the meeting."
    )
