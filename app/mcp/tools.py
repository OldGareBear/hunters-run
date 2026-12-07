"""The MCP tools: each one names a use case, says what it's for, describes its arguments
as JSON Schema, and turns the use case's view into the tool's structured result.

Most of them only read. A few make a change (scope "write"): those are listed only when
the person ticked "also let it make changes" while approving the app, and only to people
whose role lets them make that change on the website. A tool is listed only to people
whose role lets them use it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from app.mcp.encode import plain
from app.permissions import Perm, has_perm
from app.usecases import calendar, documents, duties, polls, reservations
from app.usecases.base import Actor, UseCaseError

READ = "read"
WRITE = "write"
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
# Makes something new and tells people about it; removes and overwrites nothing.
CHANGES = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}


class BadArguments(UseCaseError):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    run: Callable[[Session, Actor, dict[str, Any]], dict[str, Any]]
    properties: dict[str, Any] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    allowed: Callable[[Actor], bool] = lambda actor: True
    scope: str = READ  # the access the app needs: READ, or WRITE for a change
    consent: str = ""  # for a change: what the person allows, on the consent page

    def usable(self, actor: Actor, scopes: frozenset[str]) -> bool:
        return self.scope in scopes and self.allowed(actor)

    def listing(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": self.properties,
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": {"title": self.title, **(READ_ONLY if self.scope == READ else CHANGES)},
        }


# --- Arguments ---------------------------------------------------------------------


def _int(args: dict[str, Any], name: str, default: int | None = None) -> int:
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadArguments(f"{name} must be a whole number.")
    return value


def _str(args: dict[str, Any], name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value.strip():
        raise BadArguments(f"{name} is needed.")
    return value.strip()


def _optional_str(args: dict[str, Any], name: str) -> str:
    value = args.get(name, "")
    if not isinstance(value, str):
        raise BadArguments(f"{name} must be text.")
    return value.strip()


def _strings(args: dict[str, Any], name: str) -> list[str]:
    value = args.get(name)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise BadArguments(f"{name} must be a list of text.")
    return value


def _date(args: dict[str, Any], name: str) -> date:
    try:
        return date.fromisoformat(_str(args, name))
    except ValueError:
        raise BadArguments(f"{name} must be a date like 2027-03-01.") from None


def _days(default: int, most: int) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": most,
        "default": default,
        "description": "How many days ahead to look, from today.",
    }


def _can(*perms: Perm) -> Callable[[Actor], bool]:
    return lambda actor: any(has_perm(actor.user, p) for p in perms)


# --- The tools ---------------------------------------------------------------------


def _search(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    found = documents.search(db, actor, _str(args, "query"), limit=_int(args, "limit", 8))
    return {"passages": plain(found)}


def _list_documents(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"documents": plain(documents.list_documents(db, actor))}


def _get_document(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return plain(documents.get_document(db, actor, _int(args, "document_id")))


def _events(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"events": plain(calendar.upcoming(db, actor, days=_int(args, "days", 90)))}


def _amenities(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"amenities": plain(reservations.amenities(db, actor))}


def _open_times(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return plain(reservations.open_times(db, actor, _str(args, "space"), _date(args, "date")))


def _my_reservations(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"reservations": plain(reservations.mine(db, actor))}


def _duties(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"duties": plain(duties.upcoming(db, actor, days=_int(args, "days", 30)))}


def _polls(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"polls": plain(polls.list_polls(db, actor))}


def _poll_results(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return plain(polls.get_poll(db, actor, _int(args, "poll_id")))


def _create_poll(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = polls.create_poll(
        db,
        actor,
        question=_str(args, "question"),
        details=_optional_str(args, "details"),
        options=_strings(args, "options"),
        closes_on=_str(args, "closes_on"),
        closes_time=_optional_str(args, "closes_time"),
    )
    return {"message": done.message, "poll": plain(polls.get_poll(db, actor, done.id))}


TOOLS: tuple[Tool, ...] = (
    Tool(
        name="search_documents",
        title="Search the community's documents",
        description=(
            "Search the governing documents, rules, minutes, newsletters and other files "
            "the person may read, and return the best-matching passages with their "
            "document and page. Use it to answer questions about the community's rules "
            "and records, and cite the document titles."
        ),
        run=_search,
        properties={
            "query": {"type": "string", "description": "What to look for, in plain words."},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": documents.MAX_RESULTS,
                "default": 8,
                "description": "How many passages to return.",
            },
        },
        required=("query",),
    ),
    Tool(
        name="list_documents",
        title="List the community's documents",
        description="Every document the person may read, newest first, with its id.",
        run=_list_documents,
    ),
    Tool(
        name="get_document",
        title="Look up a document",
        description="One document's details, by the id list_documents or a search gave.",
        run=_get_document,
        properties={"document_id": {"type": "integer"}},
        required=("document_id",),
    ),
    Tool(
        name="upcoming_events",
        title="Upcoming community events",
        description=(
            "Board meetings, social events and other dates on the community calendar, "
            "soonest first, in the community's local time."
        ),
        run=_events,
        properties={"days": _days(90, calendar.MAX_DAYS)},
    ),
    Tool(
        name="list_amenities",
        title="Amenities and their booking rules",
        description=(
            "The amenities that take reservations (like a tennis court or clubhouse), "
            "their spaces, how long a booking may be, and the rules."
        ),
        run=_amenities,
        allowed=_can(Perm.RESERVATIONS_BOOK, Perm.RESERVATIONS_MANAGE),
    ),
    Tool(
        name="amenity_open_times",
        title="When an amenity is free",
        description=(
            "The free times to book one space on one day, as windows in the "
            "community's local time. Take the space slug from list_amenities."
        ),
        run=_open_times,
        properties={
            "space": {"type": "string", "description": "The space's slug."},
            "date": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
        },
        required=("space", "date"),
        allowed=_can(Perm.RESERVATIONS_BOOK, Perm.RESERVATIONS_MANAGE),
    ),
    Tool(
        name="my_reservations",
        title="My household's reservations",
        description="The household's bookings and requests that haven't ended, soonest first.",
        run=_my_reservations,
        allowed=_can(Perm.RESERVATIONS_BOOK),
    ),
    Tool(
        name="upcoming_duties",
        title="Duties due",
        description=(
            "The board's and management's duties that are overdue or coming due, with "
            "who each is assigned to and whether the date is a hard deadline."
        ),
        run=_duties,
        properties={"days": _days(30, duties.MAX_DAYS)},
        allowed=_can(Perm.DUTIES_MANAGE),
    ),
    Tool(
        name="list_polls",
        title="The community's polls",
        description=(
            "Every poll the board has put to the owners, newest first: the question, "
            "whether it's open and when it closes, how many have voted, and whether this "
            "person has voted. Votes are anonymous; voting happens on the portal."
        ),
        run=_polls,
    ),
    Tool(
        name="get_poll",
        title="A poll and its results",
        description=(
            "One poll by the id list_polls gave: its question, answers and details, and "
            "once it has closed, the votes and share for each answer. Results stay "
            "hidden while a poll is open."
        ),
        run=_poll_results,
        properties={"poll_id": {"type": "integer"}},
        required=("poll_id",),
    ),
    Tool(
        name="create_poll",
        title="Start a poll",
        description=(
            "Open an anonymous poll for every owner, as the board member signed in, just "
            "like Start a poll on the portal. It opens at once and emails everyone who may "
            "vote a link to it, and that can't be taken back (a board member can only close "
            "it early on the portal). So before calling this, show the person the exact "
            "question, details, answers and closing time, and call it only after they say "
            "yes to that. Votes are anonymous; results show once it closes."
        ),
        run=_create_poll,
        properties={
            "question": {"type": "string", "maxLength": polls.MAX_QUESTION},
            "details": {
                "type": "string",
                "maxLength": polls.MAX_DETAILS,
                "description": "Optional background shown under the question.",
            },
            "options": {
                "type": "array",
                "items": {"type": "string", "maxLength": polls.MAX_OPTION},
                "minItems": polls.MIN_OPTIONS,
                "maxItems": polls.MAX_OPTIONS,
                "description": "The answers to choose from, in the order to show them.",
            },
            "closes_on": {
                "type": "string",
                "format": "date",
                "description": "The day it closes, like 2027-01-15, in the community's time.",
            },
            "closes_time": {
                "type": "string",
                "pattern": "^[0-2][0-9]:[0-5][0-9]$",
                "description": "24-hour time it closes that day, like 20:00. Default 23:59.",
            },
        },
        required=("question", "options", "closes_on"),
        allowed=_can(Perm.POLLS_CREATE),
        scope=WRITE,
        consent="start a poll for every owner, which emails them all a link to vote",
    ),
)

BY_NAME = {t.name: t for t in TOOLS}


def available(actor: Actor, scopes: frozenset[str]) -> list[Tool]:
    return [t for t in TOOLS if t.usable(actor, scopes)]


def changes_for(actor: Actor) -> list[Tool]:
    """The changes this person could let an app make: what the consent page offers."""
    return [t for t in TOOLS if t.scope == WRITE and t.allowed(actor)]
