"""Reading a board's own calendar from its private calendar address (an iCalendar feed).

Every common calendar gives a calendar a private address that calendar apps subscribe
to: Google Calendar calls it the "Secret address in iCal format", Outlook "Publish a
calendar" (the ICS link), Apple's iCloud a public or shared calendar link. The portal
reads that address, so any association can connect whatever calendar its board's
meetings are on, with no account to sign in to and nothing to install. The address is
a password in all but name: it is kept sealed with the community's other secrets and
never shown again once saved.

This module only reads and understands the feed. It knows nothing of the database:
`occurrences` turns the feed's text into the dated meetings in a window, with repeating
meetings worked out, single dates that were moved or called off applied, and events
that were cancelled left out. app/services/board_meetings.py reconciles them with the
portal's calendar.

What is read: each event's UID, title (SUMMARY), start and end, how it repeats (RRULE,
RDATE, EXDATE), changed or called-off single dates (RECURRENCE-ID, STATUS:CANCELLED),
its place (LOCATION) and an https meeting link if the feed gives one. Descriptions and
guest lists are not kept. All-day entries (holidays, reminders) are not meetings and
are left out.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.rrule import rrulestr

MAX_BYTES = 5 * 1024 * 1024
MAX_PER_SERIES = 400  # occurrences of one repeating event in one window
DEFAULT_LENGTH = timedelta(hours=1)
_DT = re.compile(r"^(\d{8})(?:T(\d{6})(Z)?)?$")
_DURATION = re.compile(
    r"^(?P<sign>[+-])?P(?:(?P<w>\d+)W)?(?:(?P<d>\d+)D)?"
    r"(?:T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+)S)?)?$"
)


class CalendarFeedError(Exception):
    """The calendar address couldn't be read, or what it gave isn't a calendar."""


# --- The address ---------------------------------------------------------------------


def clean_address(value: str) -> str:
    """A calendar address as the portal keeps it: https only (webcal:// is the same
    address for calendar apps), no spaces. Raises CalendarFeedError otherwise."""
    value = value.strip()
    if value.lower().startswith("webcal://"):
        value = "https://" + value[len("webcal://") :]
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or re.search(r"\s", value):
        raise CalendarFeedError(
            "Paste the calendar's private address: it starts with https:// (or webcal://)."
        )
    if parts.username or parts.password:
        raise CalendarFeedError("That address has a user name or password in it.")
    return value


def address_label(value: str) -> str:
    """What the portal shows of a saved address: only where it is, never the private part."""
    host = (urlsplit(value).hostname or "").lower()
    return host or "a calendar"


def public_host(host: str) -> bool:
    """Whether every address the name has is on the public internet, so a calendar
    address can't be used to make the portal read its own network."""
    import ipaddress
    import socket

    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(
        ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses
    )


class _HideAddresses(logging.Filter):
    """The HTTP client logs every address it fetches. A calendar's private address
    works like a password, so while one is being read its log lines show only the
    host."""

    def __init__(self) -> None:
        super().__init__()
        self.secret: set[str] = set()

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secret and isinstance(record.args, tuple):
            record.args = tuple(
                f"{address_label(str(a))}/(private address)" if self._hides(str(a)) else a
                for a in record.args
            )
        return True

    def _hides(self, text: str) -> bool:
        return any(text == u or (urlsplit(u).path or u) in text for u in self.secret)


_hide = _HideAddresses()
logging.getLogger("httpx").addFilter(_hide)


def fetch(url: str, *, timeout: float = 20.0) -> str:
    """The feed's text. Redirects are followed only to other https addresses on the
    public internet. The address never reaches the logs."""
    url = clean_address(url)
    _hide.secret.add(url)
    try:
        return _fetch(url, timeout)
    finally:
        _hide.secret.discard(url)


def _fetch(url: str, timeout: float) -> str:
    import httpx

    seen = [url]
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            for _ in range(4):
                if not public_host(urlsplit(url).hostname or ""):
                    raise CalendarFeedError("the calendar address isn't on the public internet")
                with client.stream("GET", url, headers={"Accept": "text/calendar"}) as r:
                    if r.is_redirect:
                        url = clean_address(str(r.next_request.url)) if r.next_request else ""
                        if not url:
                            raise CalendarFeedError("the calendar address redirected nowhere")
                        _hide.secret.add(url)  # a redirect can carry the secret too
                        seen.append(url)
                        continue
                    if r.status_code in (401, 403, 404):
                        raise CalendarFeedError(
                            f"the calendar address was refused ({r.status_code}); it may have "
                            "been reset, so paste the current one"
                        )
                    if r.status_code != 200:
                        raise CalendarFeedError(f"the calendar answered {r.status_code}")
                    body = b""
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise CalendarFeedError("the calendar is too large to read")
                    text = body.decode("utf-8", errors="replace")
                    if "BEGIN:VCALENDAR" not in text[:2000].upper():
                        raise CalendarFeedError("that address didn't give a calendar")
                    return text
            raise CalendarFeedError("the calendar address redirected too many times")
    except httpx.HTTPError as exc:
        raise CalendarFeedError(f"the calendar couldn't be reached: {type(exc).__name__}") from exc
    finally:
        for u in seen[1:]:
            _hide.secret.discard(u)


# --- Reading the text ----------------------------------------------------------------


@dataclass
class Prop:
    name: str
    params: dict[str, str]
    value: str


@dataclass
class VEvent:
    props: list[Prop] = field(default_factory=list)

    def get(self, name: str) -> Prop | None:
        return next((p for p in self.props if p.name == name), None)

    def all(self, name: str) -> list[Prop]:
        return [p for p in self.props if p.name == name]

    def text(self, name: str) -> str:
        p = self.get(name)
        return unescape(p.value) if p else ""


def unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def _split_prop(line: str) -> Prop | None:
    quoted, cut = False, -1
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            cut = i
            break
    if cut < 1:
        return None
    head, value = line[:cut], line[cut + 1 :]
    parts = head.split(";")
    params: dict[str, str] = {}
    for part in parts[1:]:
        key, _, val = part.partition("=")
        params[key.strip().upper()] = val.strip().strip('"')
    return Prop(parts[0].strip().upper(), params, value)


def unescape(value: str) -> str:
    out, i = [], 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append("\n" if nxt in "nN" else nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse(text: str) -> list[VEvent]:
    """The VEVENTs in a calendar's text (alarms and time zone blocks skipped)."""
    events: list[VEvent] = []
    current: VEvent | None = None
    depth = 0  # components nested inside the event (VALARM)
    for line in unfold(text):
        prop = _split_prop(line)
        if prop is None:
            continue
        if prop.name == "BEGIN":
            if prop.value.strip().upper() == "VEVENT" and current is None:
                current = VEvent()
            elif current is not None:
                depth += 1
            continue
        if prop.name == "END":
            if current is not None:
                if depth:
                    depth -= 1
                elif prop.value.strip().upper() == "VEVENT":
                    events.append(current)
                    current = None
            continue
        if current is not None and not depth:
            current.props.append(prop)
    return events


def _zone(name: str | None, default: ZoneInfo) -> ZoneInfo:
    if not name:
        return default
    try:
        return ZoneInfo(name.strip().strip('"').lstrip("/"))
    except (ZoneInfoNotFoundError, ValueError):
        return default


def parse_time(prop: Prop, default: ZoneInfo) -> datetime | date:
    """One DTSTART-style value: an aware datetime, or a date for an all-day value."""
    value = prop.value.strip()
    m = _DT.match(value)
    if not m:
        raise CalendarFeedError(f"can't read the time {value!r}")
    day = datetime.strptime(m.group(1), "%Y%m%d")
    if m.group(2) is None or prop.params.get("VALUE", "").upper() == "DATE":
        return day.date()
    at = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    if m.group(3):
        return at.replace(tzinfo=UTC)
    return at.replace(tzinfo=_zone(prop.params.get("TZID"), default))


def _times(props: list[Prop], default: ZoneInfo) -> list[datetime | date]:
    """Every value of a list-valued property (EXDATE, RDATE)."""
    out: list[datetime | date] = []
    for p in props:
        for v in p.value.split(","):
            if v.strip():
                try:
                    out.append(parse_time(Prop(p.name, p.params, v), default))
                except CalendarFeedError:
                    continue
    return out


def parse_duration(value: str) -> timedelta | None:
    m = _DURATION.match(value.strip().upper())
    if not m or value.strip().upper() in ("P", "PT"):
        return None
    n = {k: int(v) for k, v in m.groupdict().items() if k != "sign" and v}
    span = timedelta(
        weeks=n.get("w", 0),
        days=n.get("d", 0),
        hours=n.get("h", 0),
        minutes=n.get("m", 0),
        seconds=n.get("s", 0),
    )
    return -span if m.group("sign") == "-" else span


# --- Dated meetings ------------------------------------------------------------------


@dataclass(frozen=True)
class Occurrence:
    """One dated meeting from the feed. `key` names this date of this event and stays
    the same when the meeting is moved, so a moved meeting is the same meeting."""

    key: str
    uid: str
    title: str
    starts_at: datetime  # aware, UTC
    ends_at: datetime  # aware, UTC
    location: str = ""
    online_link: str = ""


def _utc(at: datetime) -> datetime:
    return at.astimezone(UTC)


def _key(uid: str, original: datetime) -> str:
    return f"{uid}|{_utc(original).strftime('%Y%m%dT%H%M%SZ')}"[:300]


def _https(value: str) -> str:
    value = value.strip()
    parts = urlsplit(value)
    if parts.scheme == "https" and parts.hostname and not re.search(r"\s", value):
        return value[:500]
    return ""


def _link(ev: VEvent) -> str:
    for name in ("X-GOOGLE-CONFERENCE", "URL"):
        link = _https(ev.text(name))
        if link:
            return link
    location = ev.text("LOCATION")
    found = re.search(r"https://\S+", location)
    return _https(found.group(0)) if found else ""


def _length(ev: VEvent, start: datetime, default: ZoneInfo) -> timedelta:
    end = ev.get("DTEND")
    if end is not None:
        try:
            at = parse_time(end, default)
        except CalendarFeedError:
            at = None
        if isinstance(at, datetime) and at > start:
            return at - start
    duration = ev.get("DURATION")
    span = parse_duration(duration.value) if duration else None
    return span if span and span > timedelta(0) else DEFAULT_LENGTH


def _until_in_utc(rule: str, start: datetime) -> str:
    """dateutil needs UNTIL in UTC when the start has a zone; feeds don't always say so."""

    def fix(m: re.Match) -> str:
        value = m.group(1)
        if value.endswith("Z"):
            return m.group(0)
        if "T" in value:
            at = datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=start.tzinfo)
        else:
            day = datetime.strptime(value, "%Y%m%d")
            at = day.replace(hour=23, minute=59, second=59, tzinfo=start.tzinfo)
        return f"UNTIL={_utc(at).strftime('%Y%m%dT%H%M%SZ')}"

    return re.sub(r"UNTIL=([0-9TZ]+)", fix, rule, flags=re.I)


def _cancelled(ev: VEvent) -> bool:
    return ev.text("STATUS").strip().upper() == "CANCELLED"


def _starts(master: VEvent, start: datetime, window: tuple[datetime, datetime],
            default: ZoneInfo) -> list[datetime]:  # fmt: skip
    """The original start of every date of `master` that could fall in the window."""
    lo, hi = window
    rule = master.get("RRULE")
    found: list[datetime] = []
    if rule is not None:
        try:
            r = rrulestr("RRULE:" + _until_in_utc(rule.value.strip(), start), dtstart=start)
        except (ValueError, TypeError) as exc:
            raise CalendarFeedError(f"can't read how {master.text('SUMMARY')!r} repeats") from exc
        for at in r.xafter(lo - timedelta(days=1), inc=True):
            if at > hi or len(found) >= MAX_PER_SERIES:
                break
            found.append(at)
    else:
        found.append(start)
    for extra in _times(master.all("RDATE"), default):
        if isinstance(extra, datetime):
            found.append(extra)
    gone = {_utc(x) for x in _times(master.all("EXDATE"), default) if isinstance(x, datetime)}
    return sorted({_utc(at): at for at in found if _utc(at) not in gone}.values())


def occurrences(
    text: str | Iterable[VEvent],
    start: datetime,
    end: datetime,
    *,
    zone: str = "UTC",
) -> list[Occurrence]:
    """Every timed meeting in the feed that starts from `start` to `end` (aware
    datetimes), soonest first. `zone` is the community's time zone, for times the
    feed gives without one."""
    default = _zone(zone, ZoneInfo("UTC"))
    events = parse(text) if isinstance(text, str) else list(text)
    window = (_utc(start), _utc(end))
    masters: dict[str, VEvent] = {}
    moved: dict[str, dict[datetime, VEvent]] = {}
    for ev in events:
        uid = ev.text("UID").strip()
        if not uid or ev.get("DTSTART") is None:
            continue
        rid = ev.get("RECURRENCE-ID")
        if rid is None:
            masters[uid] = ev
            continue
        try:
            original = parse_time(rid, default)
        except CalendarFeedError:
            continue
        if isinstance(original, datetime):
            moved.setdefault(uid, {})[_utc(original)] = ev

    out: list[Occurrence] = []

    def add(uid: str, ev: VEvent, original: datetime, *, own_start: bool) -> None:
        """One date of event `uid`: `ev` is the series (dated `original`) or, with
        own_start, a changed date carrying its own start."""
        if _cancelled(ev):
            return
        try:
            first = parse_time(ev.get("DTSTART"), default)  # type: ignore[arg-type]
        except CalendarFeedError:
            return
        if not isinstance(first, datetime):
            return  # all day: not a meeting
        at = first if own_start else original
        length = _length(ev, first, default)
        if not window[0] <= _utc(at) <= window[1]:
            return
        title = " ".join(ev.text("SUMMARY").split())[:200] or "Meeting"
        out.append(
            Occurrence(
                key=_key(uid, original),
                uid=uid[:200],
                title=title,
                starts_at=_utc(at),
                ends_at=_utc(at + length),
                location=" ".join(ev.text("LOCATION").split())[:200],
                online_link=_link(ev),
            )
        )

    for uid, master in masters.items():
        changed = moved.get(uid, {})
        if _cancelled(master):
            continue
        try:
            first = parse_time(master.get("DTSTART"), default)  # type: ignore[arg-type]
        except CalendarFeedError:
            continue
        if not isinstance(first, datetime):
            continue
        # A moved date can land in the window from outside it, and the other way round.
        wide = (window[0] - timedelta(days=31), window[1] + timedelta(days=31))
        for original in _starts(master, first, wide, default):
            override = changed.get(_utc(original))
            if override is not None:
                add(uid, override, original, own_start=True)
            else:
                add(uid, master, original, own_start=False)
    for uid, changed in moved.items():  # changed dates whose series isn't in the feed
        if uid not in masters:
            for original, ev in changed.items():
                add(uid, ev, original, own_start=True)
    out.sort(key=lambda o: (o.starts_at, o.title.lower(), o.key))
    return out
