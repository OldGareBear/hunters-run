"""The community calendar: events, how they repeat, and calendar-app files for them.

A repeating event is one row. Its dates are worked out when the page is drawn, so the
board sets up "the first Monday of every month at 7 PM" once and it runs on. A single
date can be called off without touching the rest.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Event, User
from app.services.reservations import tz

KINDS: dict[str, str] = {
    "board_meeting": "Open board meeting",
    "annual_meeting": "Annual meeting",
    "special_event": "Special event",
    "other": "Other",
}

# How each repeat rule reads in the form. "monthly_weekday" is the same weekday each
# month (the first Monday, say, taken from the first date); a fifth weekday means the
# last one, since not every month has five.
REPEATS: dict[str, str] = {
    "none": "Does not repeat",
    "weekly": "Every week",
    "monthly_weekday": "Every month on the same weekday (like the first Monday)",
    "monthly_day": "Every month on the same date (like the 15th)",
    "yearly": "Every year",
}

# Ready-made starting points for the "Add" buttons. The board still picks the date.
PRESETS: dict[str, dict[str, str]] = {
    "board_meeting": {
        "title": "Open board meeting",
        "kind": "board_meeting",
        "start_time": "19:00",
        "end_time": "20:30",
        "repeat": "monthly_weekday",
        "details": "Open to all owners.",
    },
    "annual_meeting": {
        "title": "Annual meeting",
        "kind": "annual_meeting",
        "start_time": "19:00",
        "end_time": "21:00",
        "repeat": "none",
        "details": "",
    },
    "special_event": {
        "title": "",
        "kind": "special_event",
        "start_time": "",
        "end_time": "",
        "repeat": "none",
        "details": "",
    },
}

ORDINALS = ("First", "Second", "Third", "Fourth", "Last")
MAX_YEARS_AHEAD = 5


class EventError(Exception):
    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


@dataclass
class EventFields:
    title: str
    kind: str
    details: str
    location: str
    online_link: str
    starts_on: date
    start_time: time
    end_time: time | None
    repeat: str
    repeat_until: date | None


def _time(value: str, label: str, errors: list[str], required: bool) -> time | None:
    value = value.strip()
    if not value:
        if required:
            errors.append(f"{label} is required.")
        return None
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I %p", "%I:%M%p", "%I%p"):
        try:
            return datetime.strptime(value.upper(), fmt).time().replace(second=0)
        except ValueError:
            continue
    errors.append(f"{label} should be a time like 7:00 PM.")
    return None


def _date(value: str, label: str, errors: list[str], required: bool) -> date | None:
    value = value.strip()
    if not value:
        if required:
            errors.append(f"{label} is required.")
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        errors.append(f"{label} should be a date.")
        return None


def clean_link(value: str) -> str:
    """An https link, or "" for none. Anything else is refused, so the page never links
    to a script or another scheme."""
    value = value.strip()
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.netloc or re.search(r"\s", value):
        raise EventError("The online meeting link should start with https://.")
    return value


def parse_fields(
    *,
    title: str,
    kind: str,
    details: str,
    location: str,
    online_link: str,
    starts_on: str,
    start_time: str,
    end_time: str,
    repeat: str,
    repeat_until: str,
) -> EventFields:
    errors: list[str] = []
    title = " ".join(title.split())[:200]
    if not title:
        errors.append("Give the event a name.")
    if kind not in KINDS:
        errors.append("Pick what kind of event it is.")
    if repeat not in REPEATS:
        errors.append("Pick how often it repeats.")
    day = _date(starts_on, "The date", errors, required=True)
    until = _date(repeat_until, "The last date", errors, required=False)
    start = _time(start_time, "The start time", errors, required=True)
    end = _time(end_time, "The end time", errors, required=False)
    try:
        link = clean_link(online_link)
    except EventError as exc:
        errors.append(str(exc))
        link = ""
    if start and end and end <= start:
        errors.append("The end time should be after the start time.")
    if day and until and until < day:
        errors.append("The last date should be on or after the first date.")
    if errors:
        raise EventError("Please fix the following.", errors)
    assert day is not None and start is not None
    return EventFields(
        title=title,
        kind=kind,
        details=details.strip()[:5000],
        location=" ".join(location.split())[:200],
        online_link=link,
        starts_on=day,
        start_time=start,
        end_time=end,
        repeat=repeat,
        repeat_until=until if repeat != "none" else None,
    )


def save(db: Session, f: EventFields, *, by: User, event: Event | None = None) -> Event:
    if event is None:
        event = Event(created_by_id=by.id, skipped=[])
        db.add(event)
    for name in EventFields.__dataclass_fields__:
        setattr(event, name, getattr(f, name))
    # A called-off date that's no longer one of the event's dates means nothing now.
    if event.skipped:
        keep = {d.isoformat() for d in _dates(event, event.starts_on, _horizon(event))}
        event.skipped = [d for d in event.skipped if d in keep]
    db.flush()
    return event


# --- Dates ------------------------------------------------------------------------


def _nth(day: date) -> int:
    """Which weekday of the month `day` is: 0 for the first ... 4 for the last."""
    n = (day.day - 1) // 7
    return 4 if n >= 4 else n


def _weekday_in(year: int, month: int, weekday: int, n: int) -> date:
    days = [
        date(year, month, d)
        for d in range(1, calendar.monthrange(year, month)[1] + 1)
        if date(year, month, d).weekday() == weekday
    ]
    return days[-1] if n == 4 else days[n]


def _add_months(day: date, months: int) -> tuple[int, int]:
    index = day.month - 1 + months
    return day.year + index // 12, index % 12 + 1


def _horizon(event: Event) -> date:
    return event.repeat_until or event.starts_on + timedelta(days=366 * MAX_YEARS_AHEAD)


def _dates(event: Event, start: date, end: date) -> Iterator[date]:
    """Every date of `event` from `start` to `end`, called-off ones included."""
    first = event.starts_on
    end = min(end, _horizon(event)) if event.repeat != "none" else end
    if event.repeat == "none":
        if start <= first <= end:
            yield first
        return
    if event.repeat == "weekly":
        n = max(0, -(-(start - first).days // 7))
        d = first + timedelta(weeks=n)
        while d <= end:
            yield d
            d += timedelta(weeks=1)
        return
    if event.repeat == "yearly":
        for year in range(max(first.year, start.year), end.year + 1):
            last = calendar.monthrange(year, first.month)[1]
            d = date(year, first.month, min(first.day, last))
            if start <= d <= end:
                yield d
        return
    months = max(0, (start.year - first.year) * 12 + start.month - first.month)
    nth = _nth(first)
    while True:
        year, month = _add_months(first, months)
        if date(year, month, 1) > end:
            return
        if event.repeat == "monthly_weekday":
            d = _weekday_in(year, month, first.weekday(), nth)
        else:
            d = date(year, month, min(first.day, calendar.monthrange(year, month)[1]))
        if start <= d <= end and d >= first:
            yield d
        months += 1


def occurrences(event: Event, start: date, end: date) -> Iterator[date]:
    """The dates `event` happens on from `start` to `end`, inclusive."""
    skipped = set(event.skipped or [])
    for d in _dates(event, start, end):
        if d.isoformat() not in skipped:
            yield d


def is_date_of(event: Event, day: date) -> bool:
    return any(_dates(event, day, day))


def _clock(t: time) -> str:
    hour = t.hour % 12 or 12
    minutes = f":{t.minute:02d}" if t.minute else ":00"
    return f"{hour}{minutes} {'AM' if t.hour < 12 else 'PM'}"


def time_label(event: Event) -> str:
    start = _clock(event.start_time)
    return f"{start} to {_clock(event.end_time)}" if event.end_time else start


def repeat_label(event: Event) -> str:
    """How the event repeats, in words: "First Monday of every month", and so on."""
    first = event.starts_on
    weekday = calendar.day_name[first.weekday()]
    if event.repeat == "weekly":
        text = f"Every {weekday}"
    elif event.repeat == "monthly_weekday":
        text = f"{ORDINALS[_nth(first)]} {weekday} of every month"
    elif event.repeat == "monthly_day":
        text = f"Every month on the {_ordinal(first.day)}"
    elif event.repeat == "yearly":
        text = f"Every year on {first.strftime('%B')} {first.day}"
    else:
        return ""
    if event.repeat_until:
        text += f", until {event.repeat_until.strftime('%B')} {event.repeat_until.day}, "
        text += str(event.repeat_until.year)
    return text


def _ordinal(n: int) -> str:
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def local_today() -> date:
    return datetime.now(tz()).date()


@dataclass
class Upcoming:
    event: Event
    day: date


def between(db: Session, start: date, end: date) -> list[Upcoming]:
    """Every event date from `start` to `end`, inclusive, soonest first."""
    items = [Upcoming(e, d) for e in db.scalars(select(Event)) for d in occurrences(e, start, end)]
    return sorted(items, key=lambda u: (u.day, u.event.start_time, u.event.title.lower()))


def upcoming(db: Session, today: date, days: int = 183) -> list[Upcoming]:
    return between(db, today, today + timedelta(days=days))


def skip(event: Event, day: date) -> None:
    if not is_date_of(event, day):
        raise EventError("That isn't one of this event's dates.")
    if day.isoformat() not in (event.skipped or []):
        event.skipped = sorted([*(event.skipped or []), day.isoformat()])


def unskip(event: Event, day: date) -> None:
    event.skipped = [d for d in (event.skipped or []) if d != day.isoformat()]


# --- Calendar files (.ics) --------------------------------------------------------

_WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _ics_text(value: str) -> str:
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return value.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "")


def _fold(line: str) -> str:
    """Lines over 75 octets are folded, as calendar apps expect."""
    out, raw = [], line.encode()
    while len(raw) > 75:
        cut = 75 if not out else 74
        while cut and (raw[cut] & 0xC0) == 0x80:  # don't split a UTF-8 character
            cut -= 1
        out.append(raw[:cut].decode())
        raw = raw[cut:]
    out.append(raw.decode())
    return "\r\n ".join(out)


def _rrule(event: Event) -> str:
    first = event.starts_on
    if event.repeat == "weekly":
        rule = "FREQ=WEEKLY"
    elif event.repeat == "monthly_weekday":
        n = _nth(first)
        rule = f"FREQ=MONTHLY;BYDAY={-1 if n == 4 else n + 1}{_WEEKDAYS[first.weekday()]}"
    elif event.repeat == "monthly_day":
        # BYMONTHDAY skips short months; -1 keeps a 31st on each month's last day.
        rule = f"FREQ=MONTHLY;BYMONTHDAY={first.day if first.day <= 28 else -1}"
    elif event.repeat == "yearly":
        rule = "FREQ=YEARLY"
    else:
        return ""
    if event.repeat_until:
        until = datetime.combine(event.repeat_until, time(23, 59, 59), tzinfo=tz())
        rule += f";UNTIL={until.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    return rule


def ics(event: Event, *, host: str) -> str:
    """A calendar file for one event, repeating as it does, for "Add to my calendar"."""
    zone = get_settings().hoa_timezone
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    first = _first_date(event)

    def local(t: time) -> str:
        return f"TZID={zone}:{datetime.combine(first, t).strftime('%Y%m%dT%H%M%S')}"

    end = event.end_time or (datetime.combine(first, event.start_time) + timedelta(hours=1)).time()
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//HOA portal//Community calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:event-{event.id}@{host}",
        f"DTSTAMP:{stamp}",
        f"DTSTART;{local(event.start_time)}",
        f"DTEND;{local(end)}",
        f"SUMMARY:{_ics_text(event.title)}",
    ]
    rule = _rrule(event)
    if rule:
        lines.append(f"RRULE:{rule}")
        at = event.start_time.strftime("%H%M%S")
        for d in event.skipped or []:
            lines.append(f"EXDATE;TZID={zone}:{d.replace('-', '')}T{at}")
    if event.location:
        lines.append(f"LOCATION:{_ics_text(event.location)}")
    description = "\n\n".join(x for x in (event.details, event.online_link) if x)
    if description:
        lines.append(f"DESCRIPTION:{_ics_text(description)}")
    if event.online_link:
        lines.append(f"URL:{event.online_link}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"


def _first_date(event: Event) -> date:
    """The event's real first date (a monthly-weekday rule may not start on starts_on)."""
    return next(_dates(event, event.starts_on, _horizon(event)), event.starts_on)
