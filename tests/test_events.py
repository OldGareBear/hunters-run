"""The community calendar: repeating events, called-off dates, who may edit, and .ics."""

from __future__ import annotations

from datetime import date, time

from sqlalchemy import select

from app.models import AuditLog, Event
from app.permissions import Role
from app.services import events as svc

BOARD_MEETING = {
    "title": "Open board meeting",
    "kind": "board_meeting",
    "details": "Open to all owners.",
    "location": "Community room",
    "online_link": "",
    "starts_on": "2027-01-04",  # the first Monday of January 2027
    "start_time": "19:00",
    "end_time": "20:30",
    "repeat": "monthly_weekday",
    "repeat_until": "",
}


def _event(**kw) -> Event:
    base = {
        "title": "x",
        "kind": "other",
        "starts_on": date(2027, 1, 4),
        "start_time": time(19),
        "repeat": "none",
        "skipped": [],
        "repeat_until": None,
    }
    return Event(**{**base, **kw})


def test_first_monday_of_every_month():
    e = _event(repeat="monthly_weekday")
    days = list(svc.occurrences(e, date(2027, 1, 1), date(2027, 6, 30)))
    assert days == [
        date(2027, 1, 4),
        date(2027, 2, 1),
        date(2027, 3, 1),
        date(2027, 4, 5),
        date(2027, 5, 3),
        date(2027, 6, 7),
    ]
    assert all(d.weekday() == 0 and d.day <= 7 for d in days)
    assert svc.repeat_label(e) == "First Monday of every month"


def test_fifth_weekday_means_the_last_one():
    e = _event(starts_on=date(2027, 3, 29), repeat="monthly_weekday")  # 5th Monday
    assert svc.repeat_label(e) == "Last Monday of every month"
    assert list(svc.occurrences(e, date(2027, 4, 1), date(2027, 4, 30))) == [date(2027, 4, 26)]


def test_other_repeats_and_until():
    weekly = _event(repeat="weekly", repeat_until=date(2027, 1, 25))
    assert len(list(svc.occurrences(weekly, date(2027, 1, 1), date(2027, 12, 31)))) == 4
    monthly = _event(starts_on=date(2027, 1, 31), repeat="monthly_day")
    assert date(2027, 2, 28) in set(svc.occurrences(monthly, date(2027, 2, 1), date(2027, 2, 28)))
    yearly = _event(starts_on=date(2027, 5, 10), repeat="yearly")
    assert list(svc.occurrences(yearly, date(2028, 1, 1), date(2028, 12, 31))) == [
        date(2028, 5, 10)
    ]
    once = _event()
    assert list(svc.occurrences(once, date(2027, 2, 1), date(2027, 12, 31))) == []


def test_bad_fields_are_refused():
    try:
        svc.parse_fields(**{**BOARD_MEETING, "online_link": "javascript:alert(1)"})
    except svc.EventError as exc:
        assert any("https://" in e for e in exc.errors)
    else:
        raise AssertionError("should refuse a non-https link")
    try:
        svc.parse_fields(**{**BOARD_MEETING, "end_time": "18:00", "title": ""})
    except svc.EventError as exc:
        assert len(exc.errors) == 2
    else:
        raise AssertionError("should refuse")
    f = svc.parse_fields(**{**BOARD_MEETING, "start_time": "7:00 PM", "end_time": ""})
    assert f.start_time == time(19) and f.end_time is None


def test_board_sets_up_monthly_meeting_and_owners_see_it(client_for, db, monkeypatch):
    monkeypatch.setattr(svc, "local_today", lambda: date(2027, 1, 2))
    board = client_for(Role.BOARD, "board@example.com")
    form = board.get("/calendar/new?preset=board_meeting").text
    assert 'value="Open board meeting"' in form and 'value="19:00"' in form
    resp = board.post_form("/calendar", BOARD_MEETING)
    assert resp.status_code == 303
    event = db.scalar(select(Event))
    assert event.repeat == "monthly_weekday" and event.online_link == ""
    assert db.scalar(select(AuditLog).where(AuditLog.action == "event.added"))

    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    page = owner.get("/calendar").text
    assert "Open board meeting" in page and "Mon Feb 1" in page and "7:00 PM to 8:30 PM" in page
    assert "Join online" not in page
    assert "Add an event" not in page and f"/calendar/{event.id}/skip" not in page
    assert owner.get(f"/calendar/{event.id}").status_code == 403
    assert owner.post_form("/calendar", BOARD_MEETING).status_code == 403
    refused = board.post_form("/calendar", {**BOARD_MEETING, "title": ""})
    assert refused.status_code == 400 and "flash error" in refused.text


def test_link_added_later_and_a_date_called_off(client_for, db, monkeypatch):
    monkeypatch.setattr(svc, "local_today", lambda: date(2027, 1, 2))
    mgmt = client_for(Role.MANAGEMENT, "mgmt@example.com")
    mgmt.post_form("/calendar", BOARD_MEETING)
    event = db.scalar(select(Event))
    link = "https://video.example.com/j/123"
    assert (
        mgmt.post_form(f"/calendar/{event.id}", {**BOARD_MEETING, "online_link": link}).status_code
        == 303
    )
    assert mgmt.post_form(f"/calendar/{event.id}/skip", {"day": "2027-02-01"}).status_code == 303
    assert mgmt.post_form(f"/calendar/{event.id}/skip", {"day": "2027-02-02"}).status_code == 303
    db.expire_all()
    assert db.get(Event, event.id).skipped == ["2027-02-01"]
    page = client_for(Role.HOMEOWNER, "o@example.com").get("/calendar").text
    assert "Mon Feb 1" not in page and "Mon Mar 1" in page
    assert f'href="{link}"' in page and "Join online" in page

    mgmt.post_form(f"/calendar/{event.id}/unskip", {"day": "2027-02-01"})
    db.expire_all()
    assert db.get(Event, event.id).skipped == []


def test_add_to_my_calendar_file(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    board.post_form(
        "/calendar",
        {
            **BOARD_MEETING,
            "online_link": "https://video.example.com/j/1",
            "repeat_until": "2027-12-31",
        },
    )
    event = db.scalar(select(Event))
    board.post_form(f"/calendar/{event.id}/skip", {"day": "2027-09-06"})
    owner = client_for(Role.HOMEOWNER, "o@example.com")
    resp = owner.get(f"/calendar/{event.id}.ics")
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/calendar")
    body = resp.text
    assert "DTSTART;TZID=America/New_York:20270104T190000" in body
    assert "DTEND;TZID=America/New_York:20270104T203000" in body
    assert "RRULE:FREQ=MONTHLY;BYDAY=1MO;UNTIL=2028010" in body
    assert "EXDATE;TZID=America/New_York:20270906T190000" in body
    assert "LOCATION:Community room" in body and "URL:https://video.example.com/j/1" in body
    assert all(len(line.encode()) <= 75 for line in body.split("\r\n"))


def test_remove_event(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    board.post_form("/calendar", {**BOARD_MEETING, "repeat": "none"})
    event = db.scalar(select(Event))
    assert board.post_form(f"/calendar/{event.id}/remove").status_code == 303
    db.expire_all()
    assert db.scalar(select(Event)) is None
