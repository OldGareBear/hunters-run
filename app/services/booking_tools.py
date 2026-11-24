"""What Hunter can do with amenity bookings: look up open times, and get a booking ready.

Hunter never books. propose_booking checks every booking rule for the person asking and
puts a Book button under Hunter's answer; the booking is made only when that person
presses it, through the same form and checks as the Book page.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import User
from app.permissions import Perm, has_perm
from app.services import reservations as svc

MAX_PROPOSALS = 3
# Words that make a question about bookings, besides the amenities' own names.
BOOKING_WORDS = re.compile(
    r"\b(book\w*|reserv\w*|availab\w*|free|open|slots?|schedule\w*|cancel\w*)\b", re.I
)

DEFINITIONS = [
    {
        "name": "check_open_times",
        "description": (
            "The free times one bookable space has on one day, and its booking rules. "
            "Use it before suggesting or preparing a time."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "space": {"type": "string", "description": "The space's id from the list."},
                "date": {"type": "string", "description": "The day, as YYYY-MM-DD."},
            },
            "required": ["space", "date"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_booking",
        "description": (
            "Check a booking the person asked for against every rule and, if it passes, "
            "show a Book button under your answer. This does not book: the booking is "
            "made only if the person presses the button."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "space": {"type": "string", "description": "The space's id from the list."},
                "start": {
                    "type": "string",
                    "description": "Local start time, as YYYY-MM-DDTHH:MM.",
                },
                "minutes": {"type": "integer", "description": "How long, in minutes."},
                "purpose": {
                    "type": "string",
                    "description": "What it's for, in the person's words, where the amenity "
                    "asks. Otherwise empty.",
                },
            },
            "required": ["space", "start", "minutes"],
            "additionalProperties": False,
        },
    },
]

PROMPT = """

Amenity bookings: you can also look up open times and get a booking ready for the person
you're talking to. Today is {today}; times are local ({zone}).
Bookable spaces (id: name, rules):
{spaces}
- Check open times with check_open_times before you suggest or prepare a time.
- Only prepare a booking this person asked for. If the space, day, start time or length
  is unclear, ask them. Where a space asks what the booking is for, ask before preparing.
- propose_booking never books. If it succeeds, a button appears under your answer and the
  booking is made only when they press it. Say that; never say a booking is made.
- Answers about times and bookings come from the tools, not the documents, so they need
  no citation."""


def _str(value, limit: int = 200) -> str:
    return str(value)[:limit].strip() if isinstance(value, (str, int)) else ""


class BookingTools:
    """Hunter's booking tools for one person's question."""

    definitions = DEFINITIONS

    def __init__(self, db: Session, user: User, now: datetime | None = None) -> None:
        self.db = db
        self.user = user
        self.now = now or utcnow()
        self.proposals: list[dict] = []

    @classmethod
    def for_user(cls, db: Session, user: User) -> BookingTools | None:
        """None when this person can't book, or nothing is taking bookings."""
        if not has_perm(user, Perm.RESERVATIONS_BOOK):
            return None
        if not any(g.enabled for g in svc.groups()):
            return None
        return cls(db, user)

    def about_bookings(self, text: str) -> bool:
        """Whether a question with no documents behind it is worth asking the model: one
        about bookings or an amenity. Anything else gets the usual nothing-found answer
        without a model call."""
        if BOOKING_WORDS.search(text):
            return True
        words = set(re.findall(r"[a-z]{4,}", text.lower()))
        names = " ".join(
            [g.label for g in svc.groups() if g.enabled]
            + [n for g in svc.groups() if g.enabled for n in g.spaces.values()]
        ).lower()
        return bool(words & set(re.findall(r"[a-z]{4,}", names)))

    def prompt(self) -> str:
        lines = []
        for g in svc.groups():
            if not g.enabled:
                continue
            rules = " ".join(svc.rule_summary(g))
            if g.rules.ask_purpose:
                rules += " Asks what the booking is for."
            for slug, name in g.spaces.items():
                lines.append(f"- {slug}: {name}. {rules}")
        today = svc.local(self.now)
        return PROMPT.format(
            today=f"{today:%A, %B} {today.day}, {today.year}",
            zone=svc.tz().key,
            spaces="\n".join(lines),
        )

    def run(self, name: str, args: dict) -> tuple[str, bool]:
        """(result text, is_error)."""
        if not isinstance(args, dict):
            return "The tool input wasn't an object.", True
        try:
            if name == "check_open_times":
                return self.open_times(_str(args.get("space")), _str(args.get("date"))), False
            if name == "propose_booking":
                minutes = args.get("minutes")
                if not isinstance(minutes, int) or isinstance(minutes, bool):
                    return "minutes must be a whole number.", True
                return self.propose(
                    _str(args.get("space")),
                    _str(args.get("start")),
                    minutes,
                    _str(args.get("purpose") or "", 2000),
                ), False
        except svc.ReservationError as exc:
            return str(exc), True
        return f"There's no tool called {name}.", True

    def _space(self, slug: str):
        found = svc.find_space(slug)
        if found is None or not found[0].enabled:
            raise svc.ReservationError(f'There\'s no bookable space "{slug}".')
        return found

    def open_times(self, slug: str, day_text: str) -> str:
        group, name = self._space(slug)
        try:
            day = date.fromisoformat(day_text)
        except ValueError as exc:
            raise svc.ReservationError("Give the date as YYYY-MM-DD.") from exc
        r = group.rules
        opens, closes = svc.at(day, group.open_time), svc.at(day, group.close_time)
        now = svc.local(self.now)
        earliest = now + timedelta(minutes=r.min_notice_minutes)
        last_day = now.date() + timedelta(days=r.book_ahead_days)
        head = f"{name}, {day:%A, %B} {day.day}"
        if day < now.date() or day > last_day:
            return f"{head}: can't be booked (bookings open up to {last_day.isoformat()})."
        taken = svc._overlapping(self.db, slug, opens, closes, None)
        step = timedelta(minutes=r.slot_minutes)
        free: list[tuple[datetime, datetime]] = []
        t = opens
        while t + step <= closes:
            busy = any(x.start < t + step and x.end > t for x in taken)
            if not busy and t > now and t >= earliest:
                if free and free[-1][1] == t:
                    free[-1] = (free[-1][0], t + step)
                else:
                    free.append((t, t + step))
            t += step
        rules = " ".join(svc.rule_summary(group))
        if not free:
            return f"{head}: no free times. {rules}"
        spans = ", ".join(f"{svc.fmt_time(a)} to {svc.fmt_time(b)}" for a, b in free)
        return f"{head}: free {spans}. {rules}"

    def propose(self, slug: str, start_text: str, minutes: int, purpose: str) -> str:
        if len(self.proposals) >= MAX_PROPOSALS:
            raise svc.ReservationError("That's as many bookings as one answer can offer.")
        group, name = self._space(slug)
        start = svc.parse_local(start_text)
        checked = svc.check_booking(
            self.db,
            user=self.user,
            space=slug,
            start=start,
            minutes=minutes,
            purpose=purpose,
            now=self.now,
        )
        when = svc.fmt_when(start, checked.end)
        approval = group.rules.requires_approval
        self.proposals.append(
            {
                "kind": "booking",
                "space": slug,
                "space_name": name,
                "start": svc.local(start).strftime("%Y-%m-%dT%H:%M"),
                "minutes": minutes,
                "purpose": checked.purpose,
                "when": when,
                "approval": approval,
            }
        )
        then = "management reviews the request" if approval else "it's confirmed"
        return (
            f"Ready: a button to book {name}, {when}, is under your answer. Nothing is "
            f"booked until they press it; then {then}."
        )
