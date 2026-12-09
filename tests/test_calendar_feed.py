"""Reading a board's calendar feed (iCalendar): repeating meetings, moved and called-off
dates, time zones, and the address itself. Nothing here reaches the network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.services import calendar_feed as feed

NY_ZONE = """BEGIN:VTIMEZONE
TZID:America/New_York
BEGIN:DAYLIGHT
TZOFFSETFROM:-0500
TZOFFSETTO:-0400
TZNAME:EDT
DTSTART:19700308T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU
END:DAYLIGHT
BEGIN:STANDARD
TZOFFSETFROM:-0400
TZOFFSETTO:-0500
TZNAME:EST
DTSTART:19701101T020000
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU
END:STANDARD
END:VTIMEZONE"""

INTERNAL_UID = "internal-123@google.com"
PLI_UID = "pli-456@google.com"


def vevent(uid: str, start: str, end: str, title: str, *lines: str) -> str:
    """One VEVENT. `start` and `end` are local New York times unless they end in Z."""

    def when(name: str, value: str) -> str:
        return f"{name}:{value}" if value.endswith("Z") else f"{name};TZID=America/New_York:{value}"

    return "\n".join(
        ["BEGIN:VEVENT", f"UID:{uid}", when("DTSTART", start), when("DTEND", end),
         f"SUMMARY:{title}", *lines, "END:VEVENT"]
    )  # fmt: skip


def calendar(*events: str) -> str:
    body = "\n".join(
        ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Google Inc//Google Calendar 70.9054//EN",
         NY_ZONE, *events, "END:VCALENDAR"]
    )  # fmt: skip
    return body.replace("\n", "\r\n") + "\r\n"


def internal(*extra: str) -> str:
    """The board's internal meeting: the third Monday of each month, 7:15 to 8:15 PM."""
    return vevent(
        INTERNAL_UID,
        "20261221T191500",
        "20261221T201500",
        "Hunters Run Board Meeting\\, Internal",
        "RRULE:FREQ=MONTHLY;BYDAY=3MO",
        *extra,
    )


def pli(*extra: str) -> str:
    """The board's meeting with management: the first Monday of each month, 7:15 PM."""
    return vevent(
        PLI_UID,
        "20261207T191500",
        "20261207T201500",
        "Hunters Run Board Meeting with PLI",
        "RRULE:FREQ=MONTHLY;BYDAY=1MO",
        "LOCATION:Clubhouse",
        *extra,
    )


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


WINDOW = (utc(2026, 12, 9), utc(2027, 4, 30))


def test_a_repeating_meeting_in_local_time_across_daylight_saving():
    found = feed.occurrences(calendar(internal()), *WINDOW, zone="America/New_York")
    assert [o.starts_at for o in found] == [
        utc(2026, 12, 22, 0, 15),  # Dec 21, 7:15 PM EST
        utc(2027, 1, 19, 0, 15),
        utc(2027, 2, 16, 0, 15),
        utc(2027, 3, 15, 23, 15),  # Mar 15, 7:15 PM EDT
        utc(2027, 4, 19, 23, 15),
    ]
    first = found[0]
    assert first.title == "Hunters Run Board Meeting, Internal"
    assert first.ends_at - first.starts_at == timedelta(hours=1)
    assert first.key == f"{INTERNAL_UID}|20261222T001500Z"
    assert len({o.key for o in found}) == 5


def test_moved_called_off_and_cancelled_dates():
    moved = vevent(
        INTERNAL_UID,
        "20270119T183000",
        "20270119T193000",
        "Board Meeting, Internal (moved)",
        "RECURRENCE-ID;TZID=America/New_York:20270118T191500",
    )
    cancelled = vevent(
        INTERNAL_UID,
        "20270315T191500",
        "20270315T201500",
        "Hunters Run Board Meeting\\, Internal",
        "RECURRENCE-ID;TZID=America/New_York:20270315T191500",
        "STATUS:CANCELLED",
    )
    text = calendar(internal("EXDATE;TZID=America/New_York:20270215T191500"), moved, cancelled)
    found = feed.occurrences(text, *WINDOW, zone="America/New_York")
    starts = [o.starts_at for o in found]
    assert starts == [utc(2026, 12, 22, 0, 15), utc(2027, 1, 19, 23, 30), utc(2027, 4, 19, 23, 15)]
    jan = found[1]
    assert jan.title == "Board Meeting, Internal (moved)"
    assert jan.key == f"{INTERNAL_UID}|20270119T001500Z"  # the date it was moved from (UTC)
    assert jan.ends_at == utc(2027, 1, 20, 0, 30)


def test_one_off_meetings_all_day_entries_and_cancelled_events():
    text = calendar(
        vevent("adhoc@x", "20270128T230000Z", "20270129T000000Z", "Special board meeting",
               "DESCRIPTION:Agenda: budget", "URL:https://meet.example/abc"),
        "BEGIN:VEVENT\nUID:holiday@x\nDTSTART;VALUE=DATE:20270101\nSUMMARY:Holiday\nEND:VEVENT",
        vevent("off@x", "20270201T190000", "20270201T200000", "Called off", "STATUS:CANCELLED"),
    )  # fmt: skip
    found = feed.occurrences(text, *WINDOW, zone="America/New_York")
    assert [(o.title, o.starts_at) for o in found] == [
        ("Special board meeting", utc(2027, 1, 28, 23))
    ]
    assert found[0].online_link == "https://meet.example/abc"


def test_floating_times_are_the_communitys_and_duration_is_read():
    text = calendar(
        "BEGIN:VEVENT\nUID:f@x\nDTSTART:20270110T190000\nDURATION:PT90M\nSUMMARY:Float\nEND:VEVENT"
    )
    (o,) = feed.occurrences(text, *WINDOW, zone="America/New_York")
    assert o.starts_at == utc(2027, 1, 11, 0) and o.ends_at == utc(2027, 1, 11, 1, 30)


def test_folded_lines_and_nested_alarms():
    text = calendar(
        "BEGIN:VEVENT\nUID:fold@x\nDTSTART:20270110T150000Z\nDTEND:20270110T160000Z\n"
        "SUMMARY:A very long title that the cal\n endar folded onto a second line\n"
        "BEGIN:VALARM\nACTION:DISPLAY\nDESCRIPTION:Reminder\nEND:VALARM\nEND:VEVENT"
    )
    (o,) = feed.occurrences(text, *WINDOW)
    assert o.title == "A very long title that the calendar folded onto a second line"


def test_a_series_that_ended():
    text = calendar(internal().replace("BYDAY=3MO", "BYDAY=3MO;UNTIL=20270110T000000Z"))
    found = feed.occurrences(text, *WINDOW, zone="America/New_York")
    assert [o.starts_at for o in found] == [utc(2026, 12, 22, 0, 15)]


def test_the_address():
    assert feed.clean_address(" webcal://calendar.google.com/x/basic.ics ") == (
        "https://calendar.google.com/x/basic.ics"
    )
    for bad in ("http://calendar.google.com/x.ics", "calendar.google.com", "https://u:p@h/x"):
        with pytest.raises(feed.CalendarFeedError):
            feed.clean_address(bad)
    secret = "https://calendar.google.com/calendar/ical/board%40x/private-abc123/basic.ics"
    assert feed.address_label(secret) == "calendar.google.com"


def test_addresses_off_the_public_internet_are_never_read(monkeypatch):
    assert not feed.public_host("127.0.0.1")
    assert not feed.public_host("10.1.2.3")
    assert not feed.public_host("169.254.169.254")
    with pytest.raises(feed.CalendarFeedError, match="public internet"):
        feed.fetch("https://127.0.0.1/calendar.ics")
    monkeypatch.setattr(
        "socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("142.250.80.46", 443))]
    )
    assert feed.public_host("calendar.google.com")


def test_the_private_address_never_reaches_the_logs(monkeypatch, caplog):
    """The HTTP client logs each address it fetches; a calendar's private address
    must show only its host, redirects included."""
    import logging

    import httpx

    secret = (
        "https://calendar.google.com/calendar/ical/board%40example.com/private-s3cret/basic.ics"
    )
    moved = "https://calendar.google.com/calendar/ical/board%40example.com/private-s3cret2/b.ics"
    body = calendar(vevent(INTERNAL_UID, "20261221T191500", "20261221T201500", "Board"))

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == secret:
            return httpx.Response(302, headers={"Location": moved})
        return httpx.Response(200, text=body)

    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(answer), **kw)
    )
    monkeypatch.setattr(feed, "public_host", lambda host: True)
    with caplog.at_level(logging.INFO, logger="httpx"):
        assert "BEGIN:VCALENDAR" in feed.fetch(secret)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "HTTP Request" in logged and "calendar.google.com" in logged
    assert "s3cret" not in logged
    assert not feed._hide.secret
