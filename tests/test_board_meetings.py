"""The board's own calendar: reading it in, reconciling it with the community calendar,
the board's page, and the meetings section of the duties email. The calendar is faked:
nothing reaches the network."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import func, select

from app import communities
from app.config import get_settings
from app.models import AuditLog, BoardMeeting, Event, SyncState, as_utc
from app.permissions import Role
from app.services import board_meetings as svc
from app.services import calendar_feed
from app.services import weekly_review as wr
from app.tenancy import DEFAULT_COMMUNITY_ID
from tests.test_calendar_feed import INTERNAL_UID, PLI_UID, calendar, internal, pli, vevent

SECRET = "https://calendar.google.com/calendar/ical/board%40example/private-s3cret/basic.ics"
NOW = datetime(2026, 12, 9, 15, tzinfo=UTC)
ADHOC = vevent("adhoc@x", "20270128T230000Z", "20270129T000000Z", "Special board meeting")
FEED = calendar(internal(), pli(), ADHOC)


def connect(db, url: str = SECRET) -> None:
    communities.set_secret(db, DEFAULT_COMMUNITY_ID, "board_calendar_url", url)
    db.commit()
    communities.clear_cache()


@pytest.fixture
def open_meeting(db) -> Event:
    """The community calendar's open board meeting: first Monday, 7:00 to 7:15 PM."""
    event = Event(
        title="Open board meeting",
        kind="board_meeting",
        starts_on=date(2026, 12, 7),
        start_time=time(19),
        end_time=time(19, 15),
        repeat="monthly_weekday",
        location="Clubhouse",
    )
    db.add(event)
    db.commit()
    return event


def _rows(db) -> list[BoardMeeting]:
    return list(db.scalars(select(BoardMeeting).order_by(BoardMeeting.starts_at)))


def test_the_address_is_a_sealed_secret(db):
    connect(db)
    assert get_settings().board_calendar_url == SECRET
    assert svc.calendar_label() == "calendar.google.com"
    from app.models import Community

    row = db.get(Community, DEFAULT_COMMUNITY_ID)
    assert "s3cret" not in row.secrets and "board_calendar_url" not in (row.settings or {})
    connect(db, "")
    assert get_settings().board_calendar_url == "" and not svc.configured()


def test_first_read_adds_the_series_and_links_the_open_meeting(db, open_meeting):
    connect(db)
    events_before = db.scalar(select(func.count(Event.id)))
    result = svc.sync(db, now=NOW, fetcher=lambda url: FEED)
    # Through April 8: four internal meetings, four with management, one extra.
    assert (result.read, result.added, result.linked) == (9, 9, 4)
    rows = _rows(db)
    linked = [r for r in rows if r.event_id is not None]
    assert {r.key.split("|")[0] for r in linked} == {PLI_UID}
    assert all(r.event_id == open_meeting.id for r in linked)
    assert {r.key.split("|")[0] for r in rows if r.event_id is None} == {INTERNAL_UID, "adhoc@x"}
    assert db.scalar(select(func.count(Event.id))) == events_before  # never changed

    state = db.scalar(select(SyncState).where(SyncState.source == svc.SOURCE))
    assert state.last_summary["added"] == 9 and state.last_error == ""
    assert not svc.due(db, NOW + timedelta(days=1))
    assert svc.due(db, NOW + timedelta(days=7))


def test_the_board_sees_its_meetings_and_owners_never_do(db, open_meeting):
    connect(db)
    svc.sync(db, now=NOW, fetcher=lambda url: FEED)
    board = svc.upcoming(db, date(2026, 12, 9), 45, board=True)
    titles = [(m.day, m.title, m.board_only) for m in board]
    assert (date(2026, 12, 21), "Hunters Run Board Meeting, Internal", True) in titles
    assert (date(2027, 1, 4), "Open board meeting", False) in titles
    # The meeting with management is the open meeting's evening: listed once, not twice.
    assert not any("PLI" in t for _, t, _ in titles)
    everyone = svc.upcoming(db, date(2026, 12, 9), 45, board=False)
    assert [m.title for m in everyone] == ["Open board meeting"]


def test_moved_and_called_off_meetings_are_reconciled(db, open_meeting):
    connect(db)
    svc.sync(db, now=NOW, fetcher=lambda url: FEED)
    moved = vevent(
        INTERNAL_UID,
        "20270119T183000",
        "20270119T193000",
        "Hunters Run Board Meeting, Internal",
        "RECURRENCE-ID;TZID=America/New_York:20270118T191500",
    )
    changed = calendar(
        internal("EXDATE;TZID=America/New_York:20270215T191500"),
        pli("EXDATE;TZID=America/New_York:20270104T191500"),
        moved,
    )
    result = svc.sync(db, now=NOW + timedelta(days=7), fetcher=lambda url: changed)
    assert (result.added, result.moved, result.cancelled) == (0, 1, 3)  # Feb 15, Jan 4, extra

    jan = db.scalar(
        select(BoardMeeting).where(BoardMeeting.key == f"{INTERNAL_UID}|20270119T001500Z")
    )
    assert jan.status == "scheduled"
    assert as_utc(jan.starts_at) == datetime(2027, 1, 19, 23, 30, tzinfo=UTC)
    gone = [m.title for m in svc.cancelled_ahead(db, NOW)]
    assert gone == ["Special board meeting", "Hunters Run Board Meeting, Internal"]
    # The open meeting on Jan 4 is still on the community calendar, with a note for the board.
    board = svc.upcoming(db, date(2027, 1, 1), 10, board=True)
    jan4 = next(m for m in board if m.day == date(2027, 1, 4))
    assert jan4.title == "Open board meeting" and "No longer on the board's calendar" in jan4.note
    assert not svc.upcoming(db, date(2027, 1, 1), 10, board=False)[0].note

    # Back on the calendar: scheduled again.
    again = svc.sync(db, now=NOW + timedelta(days=14), fetcher=lambda url: FEED)
    assert again.moved >= 3 and not svc.cancelled_ahead(db, NOW)


def test_a_failed_read_is_kept_and_tried_again_the_next_day(db):
    connect(db)

    def broken(url):
        raise calendar_feed.CalendarFeedError("the calendar answered 500")

    with pytest.raises(calendar_feed.CalendarFeedError):
        svc.sync(db, now=NOW, fetcher=broken)
    state = db.scalar(select(SyncState).where(SyncState.source == svc.SOURCE))
    assert "500" in state.last_error
    assert not svc.due(db, NOW + timedelta(hours=2))
    assert svc.due(db, NOW + timedelta(days=1))


def test_nothing_is_read_until_a_calendar_is_connected(db):
    assert not svc.due(db, NOW)
    assert svc.sync_if_due(db, now=NOW) is None
    with pytest.raises(calendar_feed.CalendarFeedError):
        svc.sync(db, now=NOW, fetcher=lambda url: FEED)


# --- The page ---------------------------------------------------------------------------


def test_connecting_from_the_page(client_for, db, monkeypatch, open_meeting):
    fetched = []

    def fake_fetch(url, **kw):
        fetched.append(url)
        return FEED

    monkeypatch.setattr(calendar_feed, "fetch", fake_fetch)
    board = client_for(Role.BOARD, "board@example.com")
    page = board.get("/board-meetings").text
    assert "Secret address in iCal format" in page and "Board only" not in page

    refused = board.post_form("/board-meetings/connect", {"address": "http://x.example/c.ics"})
    assert refused.status_code == 303 and not fetched
    assert not svc.configured()

    resp = board.post_form("/board-meetings/connect", {"address": SECRET})
    assert resp.status_code == 303 and fetched == [SECRET]
    communities.clear_cache()
    assert get_settings().board_calendar_url == SECRET
    assert db.scalar(select(func.count(BoardMeeting.id))) > 0
    page = board.get("/board-meetings").text
    assert "calendar.google.com" in page and "s3cret" not in page
    assert "Hunters Run Board Meeting, Internal" in page and "Board only" in page
    audit = db.scalar(select(AuditLog).where(AuditLog.action == "board_calendar.connected"))
    assert "s3cret" not in str(audit.details)

    assert board.post_form("/board-meetings/sync").status_code == 303
    assert board.post_form("/board-meetings/disconnect").status_code == 303
    communities.clear_cache()
    assert not svc.configured()
    assert db.scalar(select(func.count(BoardMeeting.id))) == 0


def test_without_a_sealing_key_the_page_says_so(client_for, db, monkeypatch):
    """A deployment with no SECRETS_ENCRYPTION_KEY can't keep the address: the page
    says what's missing and saving explains it, rather than failing."""
    from app.security import secretbox

    def no_key():
        raise secretbox.SecretsUnavailable("SECRETS_ENCRYPTION_KEY isn't set")

    fetched = []
    monkeypatch.setattr(secretbox, "_key", no_key)
    monkeypatch.setattr(calendar_feed, "fetch", lambda url, **kw: fetched.append(url) or FEED)
    board = client_for(Role.BOARD, "board@example.com")
    page = board.get("/board-meetings").text
    assert "SECRETS_ENCRYPTION_KEY" in page and "Save and read it" not in page

    resp = board.post_form("/board-meetings/connect", {"address": SECRET})
    assert resp.status_code == 303 and not fetched
    communities.clear_cache()
    assert not svc.configured()


def test_only_the_board_has_the_page(client_for, db):
    for role in (Role.HOMEOWNER, Role.MANAGEMENT):
        other = client_for(role, f"{role.value}@example.com")
        assert other.get("/board-meetings").status_code == 403
        assert other.post_form("/board-meetings/connect", {"address": SECRET}).status_code == 403
        assert "/board-meetings" not in other.get("/calendar").text
    admin = client_for(Role.ADMIN, "admin@example.com")
    assert admin.get("/board-meetings").status_code == 200
    assert "/board-meetings" in admin.get("/calendar").text


# --- The duties email -------------------------------------------------------------------


def test_duties_email_lists_the_meetings_coming_up(db, make_user, open_meeting):
    connect(db)
    svc.sync(db, now=NOW, fetcher=lambda url: FEED)
    board = wr.reader_for(make_user(Role.BOARD, "b1@example.com"))
    mgmt = wr.reader_for(make_user(Role.MANAGEMENT, "m@example.com"))
    today = date(2026, 12, 14)
    for_board = wr.meetings_for(db, board, today)
    assert [m["title"] for m in for_board] == ["Hunters Run Board Meeting, Internal"]
    assert for_board[0]["board_only"] and for_board[0]["when"] == "Mon Dec 21, 7:15 PM"
    for_mgmt = wr.meetings_for(db, mgmt, date(2026, 12, 30))
    assert [m["title"] for m in for_mgmt] == ["Open board meeting"]
    assert for_mgmt[0]["where"] == "Clubhouse"

    from app.email.outbox import render

    p = wr.Plan("plain", "", [])
    ctx = wr.email_for(db, p, board, [])
    ctx["meetings"] = for_board
    text, html = render("weekly_review", **ctx)
    assert "Duties" in text and "Upcoming meetings and events" in text
    assert "Mon Dec 21, 7:15 PM: Hunters Run Board Meeting, Internal (board only)" in text
    assert "Upcoming meetings and events" in html
