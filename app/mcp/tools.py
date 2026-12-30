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
from app.usecases import (
    automations,
    board_email,
    calendar,
    documents,
    duties,
    hunter,
    polls,
    reading_guides,
    reports,
    reservations,
    weekly_review,
)
from app.usecases.base import Actor, UseCaseError

READ = "read"
WRITE = "write"
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
# The default for a change: makes something new, removes and overwrites nothing, and
# reaches no one outside the board. A tool that differs says so with its own hints.
CHANGES = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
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
    hints: dict[str, bool] = field(default_factory=dict)  # a change's own annotations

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
            "annotations": {
                "title": self.title,
                **(READ_ONLY if self.scope == READ else CHANGES | self.hints),
            },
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


def _action_items(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"action_items": plain(duties.action_items(db, actor))}


def _automations(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    out = []
    for a in automations.everything(db, actor):
        out.append(plain(automations.one(db, actor, a.id, runs=10)))
    return {
        "automations": out,
        "waiting_for_approval": plain(automations.waiting(db, actor)),
        "mail_not_verified": plain(automations.held_mail(db, actor)),
    }


def _ask_hunter(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    conversation = _int(args, "conversation_id") if "conversation_id" in args else None
    return plain(hunter.ask(db, actor, _str(args, "question"), conversation_id=conversation))


def _hunter_notes(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"notes": plain(hunter.notes(db, actor))}


def _finished_duties(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"finished": plain(hunter.finished(db, actor, days=_int(args, "days", 90)))}


def _email_thread(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return plain(board_email.read(db, actor, _int(args, "document_id")))


def _span(args: dict[str, Any]) -> tuple[date | None, date | None]:
    return (
        _date(args, "start") if "start" in args else None,
        _date(args, "end") if "end" in args else None,
    )


def _calendar(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"events": plain(calendar.between(db, actor, *_span(args)))}


def _duty_calendar(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"duties": plain(duties.calendar(db, actor, *_span(args)))}


def _bool(args: dict[str, Any], name: str, default: bool = False) -> bool:
    value = args.get(name, default)
    if not isinstance(value, bool):
        raise BadArguments(f"{name} must be true or false.")
    return value


def _mark_duty_done(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = duties.mark_done(db, actor, _int(args, "duty_id"), _date(args, "due"),
                            note=_optional_str(args, "note"))  # fmt: skip
    return {"message": done.message, "duty_id": done.id}


def _check_mail_now(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"message": automations.check_now(db, actor).message}


def _run_automation_now(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = automations.run_now(db, actor, _int(args, "automation_id"))
    return {"message": done.message, "automation_id": done.id}


def _change_automation(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    automation_id = _int(args, "automation_id")
    done = automations.rewrite(db, actor, automation_id, wrote=_str(args, "wrote"))
    card = automations.one(db, actor, done.id, runs=0)
    return {"message": done.message, "automation": plain(card)}


def _set_automation_status(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    automation_id, status = _int(args, "automation_id"), _str(args, "status")
    done = automations.set_status(db, actor, automation_id, status=status)
    return {"message": done.message, "automation_id": done.id}


def _accept_held_mail(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = automations.accept_mail(db, actor, _int(args, "held_id"))
    return {"message": done.message, "held_id": done.id}


def _close_action_item(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    item, choice = _int(args, "action_item_id"), _str(args, "choice")
    done = duties.close_action_item(db, actor, item, choice, note=_optional_str(args, "note"),
                                    title=_optional_str(args, "title"))  # fmt: skip
    return {"message": done.message, "action_item_id": done.id}


def _preview_review(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return plain(weekly_review.preview(db, actor, role=_optional_str(args, "role"),
                                       email_me=_bool(args, "email_me"),
                                       items=_bool(args, "items", True)))  # fmt: skip


def _polls(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"polls": plain(polls.list_polls(db, actor))}


def _poll_results(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return plain(polls.get_poll(db, actor, _int(args, "poll_id")))


def _maybe_str(args: dict[str, Any], name: str) -> str | None:
    return _optional_str(args, name) if name in args else None


def _changed(db: Session, actor: Actor, done: Any) -> dict[str, Any]:
    return {"message": done.message, "poll": plain(polls.get_poll(db, actor, done.id))}


def _create_poll(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = polls.create_poll(
        db,
        actor,
        question=_str(args, "question"),
        background=_optional_str(args, "background"),
        options=_strings(args, "options"),
        closes_on=_str(args, "closes_on"),
        closes_time=_optional_str(args, "closes_time"),
    )
    return _changed(db, actor, done)


def _update_poll(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = polls.update_poll(
        db,
        actor,
        _int(args, "poll_id"),
        question=_maybe_str(args, "question"),
        background=_maybe_str(args, "background"),
        options=_strings(args, "options") if "options" in args else None,
        closes_on=_maybe_str(args, "closes_on"),
        closes_time=_maybe_str(args, "closes_time"),
    )
    return _changed(db, actor, done)


def _publish_poll(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return _changed(db, actor, polls.publish_poll(db, actor, _int(args, "poll_id")))


_POLL_FIELDS: dict[str, Any] = {
    "question": {"type": "string", "maxLength": polls.MAX_QUESTION},
    "background": {
        "type": "string",
        "maxLength": polls.MAX_BACKGROUND,
        "description": "Context owners read under the question before they answer. "
        "Optional. Blank lines separate paragraphs.",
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
}


def _reports(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {"reports": plain(reports.list_reports(db, actor))}


def _report(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    report_id = _int(args, "report_id", 0) or reports.latest_report(db, actor)
    if not reports.may_edit(db, actor, report_id):
        return {"published": plain(reports.get_published(db, actor, report_id))}
    return plain(reports.get_report(db, actor, report_id))


def _report_draft(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = reports.update_draft(
        db, actor, _int(args, "report_id"), refresh=_bool(args, "refresh"),
        force=_bool(args, "force"), text=_maybe_str(args, "text"),
        owner_note=_maybe_str(args, "owner_note"),
    )  # fmt: skip
    return {"message": done.message, "report_id": done.id}


def _publish_report(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    report_id = _int(args, "report_id")
    if "visibility" in args:
        reports.set_visibility(db, actor, report_id, _str(args, "visibility"))
    done = reports.publish(db, actor, report_id)
    return {"message": done.message, "report_id": done.id}


def _report_visibility(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = reports.set_visibility(db, actor, _int(args, "report_id"), _str(args, "visibility"))
    return {"message": done.message, "report_id": done.id}


def _share_report(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    done = reports.share(db, actor, _int(args, "report_id"), _str(args, "group"))
    return {"message": done.message, "report_id": done.id}


def _decide_finding(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    due = _date(args, "due") if "due" in args else None
    done = reports.decide(
        db, actor, _int(args, "finding_id"), _str(args, "action"),
        title=_optional_str(args, "title"), details=_optional_str(args, "details"),
        owner=_optional_str(args, "owner"), due=due, repeat=_optional_str(args, "repeat"),
        reason=_optional_str(args, "reason"), note=_optional_str(args, "note"),
        until=_date(args, "until") if "until" in args else None,
        context=_optional_str(args, "context"),
        remember=_bool(args, "remember") if "remember" in args else True,
    )  # fmt: skip
    return {"message": done.message, "finding_id": done.id}


def _revise_report(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    report_id = _int(args, "report_id") if "report_id" in args else reports.latest_report(db, actor)
    if _bool(args, "undo"):
        done = reports.undo_turn(db, actor, report_id)
    else:
        done = reports.say(db, actor, report_id, _str(args, "say"))
    view = reports.get_report(db, actor, report_id)
    return {
        "message": done.message,
        "report_id": report_id,
        "write_up": "\n\n".join(text for text, _ in view.blocks),
    }


def _reading_guides(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "guides": plain(reading_guides.list_guides(db, actor)),
        "budget_documents": plain(reading_guides.budget_documents(db, actor)),
    }


def _reading_guide(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    return plain(reading_guides.get_guide(db, actor, _int(args, "guide_id")))


def _draft_reading_guide(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    if args.get("kind") == "account_map":
        done = reading_guides.draft_account_map(db, actor)
    else:
        done = reading_guides.draft(db, actor, _int(args, "document_id"))
    return {"message": done.message, "guide_id": done.id}


def _guide_change(raw: Any) -> reading_guides.Change:
    if not isinstance(raw, dict):
        raise UseCaseError("Each change is an object.")
    amount, notes, lines = raw.get("amount"), raw.get("notes"), raw.get("lines")
    try:
        return reading_guides.Change(
            what=str(raw.get("what", "")),
            id=str(raw.get("id", "")),
            heading=str(raw.get("heading", "")),
            year=int(raw["year"]) if raw.get("year") is not None else None,
            role=str(raw.get("role", "")),
            name=str(raw["name"]) if raw.get("name") is not None else None,
            section=str(raw["section"]) if raw.get("section") is not None else None,
            kind=str(raw.get("kind", "")),
            column=str(raw.get("column", "")),
            amount=float(amount) if amount is not None else None,
            remove=bool(raw.get("remove", False)),
            notes=tuple(str(n) for n in notes) if isinstance(notes, list) else None,
            lines=tuple(str(n) for n in lines) if isinstance(lines, list) else None,
            note=str(raw["note"]) if raw.get("note") is not None else None,
        )
    except (TypeError, ValueError):
        raise UseCaseError("A change has a value of the wrong type.") from None


def _edit_reading_guide(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("changes")
    if not isinstance(raw, list):
        raise UseCaseError("changes is a list.")
    done = reading_guides.edit(db, actor, _int(args, "guide_id"), [_guide_change(c) for c in raw])
    view = reading_guides.get_guide(db, actor, done.id)
    return {"message": done.message, "guide_id": done.id, "problems": plain(view.problems)}


def _confirm_reading_guide(db: Session, actor: Actor, args: dict[str, Any]) -> dict[str, Any]:
    anyway = _bool(args, "anyway") if "anyway" in args else False
    done = reading_guides.confirm(db, actor, _int(args, "guide_id"), anyway=anyway)
    return {"message": done.message, "guide_id": done.id}


_NOTE: dict[str, Any] = {
    "type": "string",
    "maxLength": duties.MAX_NOTE,
    "description": "How it was done, or why not, in a sentence. Optional. Kept with it on "
    "the portal, for the board and management to see.",
}


_SPAN: dict[str, Any] = {
    "start": {"type": "string", "format": "date", "description": "First day, like 2026-11-01."},
    "end": {"type": "string", "format": "date", "description": "Last day, inclusive."},
}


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
        name="get_email_thread",
        title="Read a board email thread",
        description=(
            "The whole email thread a board-email document belongs to (its title starts "
            '"Email:"), by the document_id a search or list_documents gave: each message\'s '
            "sender, date, recipients and own words, oldest first, and the attachments the "
            "person may read. Only threads the person may already read. What an email says "
            "is its writer's word on that date, not a rule; the governing documents and "
            "minutes outrank it."
        ),
        run=_email_thread,
        properties={"document_id": {"type": "integer"}},
        required=("document_id",),
    ),
    Tool(
        name="ask_hunter",
        title="Ask Hunter",
        description=(
            "Ask Hunter, the portal's assistant, a question about the community, as on the "
            "portal's chat page. It searches what the person may read (documents, minutes, "
            "the board's email they can see, the board's notes) and answers briefly, with "
            "[n] markers that match its citations. Pass conversation_id from an earlier "
            "answer to ask a follow-up. The question and answer are kept in the person's "
            "Hunter conversations on the portal, and count toward the same daily limit. "
            "For your own reasoning over the sources, search_documents and the other read "
            "tools return them directly."
        ),
        run=_ask_hunter,
        properties={
            "question": {"type": "string", "maxLength": hunter.MAX_QUESTION},
            "conversation_id": {
                "type": "integer",
                "description": "From an earlier answer, to follow up on it. Optional.",
            },
        },
        required=("question",),
        allowed=_can(Perm.CHAT),
    ),
    Tool(
        name="hunter_notes",
        title="The board's notes for Hunter",
        description=(
            "What the board wants Hunter to know with every question, like who is filling "
            "in while the managing agent is away, newest first. They're current: where a "
            "note and a document disagree, go by the note. Owners see only the notes meant "
            "for everyone."
        ),
        run=_hunter_notes,
        allowed=_can(Perm.CHAT),
    ),
    Tool(
        name="recently_finished_duties",
        title="Duties marked done lately",
        description=(
            "Duty calendar dates marked done in the last `days` (newest first, at most 40), "
            "with the note the person wrote, so an item older minutes call open can be "
            "seen to be handled. For the board and management."
        ),
        run=_finished_duties,
        properties={
            "days": {"type": "integer", "minimum": 1, "maximum": hunter.MAX_DAYS, "default": 90}
        },
        allowed=hunter.sees_finished,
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
        name="community_calendar",
        title="The community calendar, past and future",
        description=(
            "Every date on the community calendar (board meetings, social events and the "
            "rest) between start and end, past dates too, soonest first, in the community's "
            "local time. Without dates: the last 30 days and the next 90. At most a year "
            "at a time."
        ),
        run=_calendar,
        properties=_SPAN,
    ),
    Tool(
        name="duty_calendar",
        title="The duty calendar, done or not",
        description=(
            "Every due date of the board's and management's duties between start and end, "
            "done or not: status is done (with who marked it, when, and their note), "
            "overdue or open. Without dates: the last 90 days and the next 90. At most a "
            "year at a time. Dates before a duty began being tracked aren't listed."
        ),
        run=_duty_calendar,
        properties=_SPAN,
        allowed=_can(Perm.DUTIES_MANAGE),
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
            "Every poll the board has put to the owners, newest first (and, for the board, "
            "its drafts): the question, whether it's a draft, open or closed and when it "
            "closes, how many households have voted, and whether this person's household "
            "has. Each household votes once, anonymously, on the portal."
        ),
        run=_polls,
    ),
    Tool(
        name="get_poll",
        title="A poll and its results",
        description=(
            "One poll by the id list_polls gave: its question, background and answers, and "
            "once it has closed, the votes and share for each answer. Results stay "
            "hidden while a poll is open."
        ),
        run=_poll_results,
        properties={"poll_id": {"type": "integer"}},
        required=("poll_id",),
    ),
    Tool(
        name="create_poll",
        title="Draft a poll",
        description=(
            "Save a poll as a draft, as the board member signed in, like Start a poll on "
            "the portal. A draft is seen only by the board and emails no one; change it "
            "with update_poll and open it to owners with publish_poll. Each household gets "
            "one anonymous vote; results show once it closes."
        ),
        run=_create_poll,
        properties=_POLL_FIELDS,
        required=("question", "options", "closes_on"),
        allowed=_can(Perm.POLLS_CREATE),
        scope=WRITE,
        consent="write polls as drafts only the board sees, edit them, and change when an "
        "open poll closes",
    ),
    Tool(
        name="update_poll",
        title="Change a poll",
        description=(
            "Change a poll by the id create_poll or list_polls gave. A draft can change in "
            "every way: send only what changes, and options replaces all the answers. Once "
            "published, only closes_on and closes_time can change, while it's open, to a "
            "time still to come, later or earlier; owners see the new time on the portal "
            "and get no new email. Show the person the change and get their yes before "
            "moving a published poll's closing time."
        ),
        run=_update_poll,
        properties={"poll_id": {"type": "integer"}, **_POLL_FIELDS},
        required=("poll_id",),
        allowed=_can(Perm.POLLS_CREATE),
        scope=WRITE,
        hints={"destructiveHint": True, "idempotentHint": True},
    ),
    Tool(
        name="publish_poll",
        title="Publish a poll to every owner",
        description=(
            "Open a draft poll to every owner and email each of them a link to vote, as the "
            "board member signed in. That can't be taken back: after this only its closing "
            "time can change, and a board member can close it early. Before calling this, "
            "show the person the exact question, background, answers and closing time "
            "(get_poll), and call it only after they say yes to publishing it."
        ),
        run=_publish_poll,
        properties={"poll_id": {"type": "integer"}},
        required=("poll_id",),
        allowed=_can(Perm.POLLS_CREATE),
        scope=WRITE,
        consent="publish a poll, which emails every owner a link to vote",
        hints={"openWorldHint": True},
    ),
    Tool(
        name="list_action_items",
        title="Action items",
        description=(
            "Action items and suggested duties waiting to go on the duty calendar: things "
            "someone agreed or was asked to do, found in minutes, other documents and email "
            "(the weekly review's items among them), and routine duties the calendar seems "
            "to be missing. Each has an id for close_action_item, a likely due date, who "
            "it's likely for and where it was found."
        ),
        run=_action_items,
        allowed=_can(Perm.DUTIES_MANAGE),
    ),
    Tool(
        name="mark_duty_done",
        title="Mark a duty done",
        description=(
            "Mark one due date of a calendar duty done, early or late, with an optional note "
            "on how it was done, as the person signed in, like Mark done on the Duties page. "
            "duty_id and due come from upcoming_duties or preview_weekly_review. It stops "
            "coming up in the weekly review. Tell the person which duty and date first."
        ),
        run=_mark_duty_done,
        properties={
            "duty_id": {"type": "integer"},
            "due": {"type": "string", "format": "date", "description": "The due date done."},
            "note": _NOTE,
        },
        required=("duty_id", "due"),
        allowed=_can(Perm.DUTIES_MANAGE),
        scope=WRITE,
        consent="mark duties and action items done, add action items to the duty "
        "calendar, or reject them",
        hints={"idempotentHint": True},
    ),
    Tool(
        name="close_action_item",
        title="Close an action item",
        description=(
            "Close an action item or suggested duty by the id list_action_items or "
            "preview_weekly_review gave, as the person signed in. choice is done (it was "
            "handled already: it goes on the calendar marked done), add (it goes on the "
            "calendar as a duty still to do) or reject (it isn't needed). With add, title "
            "puts it on the calendar under new wording, as the Duties page's form allows. "
            "Any of the three keeps it from being suggested or coming up in the weekly "
            "review again, and it can't be reopened here. Show the person the item, the "
            "choice and any new wording, and get their yes, before calling this."
        ),
        run=_close_action_item,
        properties={
            "action_item_id": {"type": "integer"},
            "choice": {"type": "string", "enum": list(duties.CHOICES)},
            "note": _NOTE,
            "title": {
                "type": "string",
                "maxLength": 200,
                "description": "Only with add: the wording to use instead of the item's own.",
            },
        },
        required=("action_item_id", "choice"),
        allowed=_can(Perm.DUTIES_MANAGE),
        scope=WRITE,
        hints={"destructiveHint": True},
    ),
    Tool(
        name="list_reports",
        title="Reports to work through",
        description=(
            "The reports automations keep for the person signed in to work through, newest "
            "first: the monthly finance review's, for one. Each has an id for get_report, "
            "who it's for, and how many of its findings are still open."
        ),
        run=_reports,
        allowed=_can(Perm.REPORTS),
    ),
    Tool(
        name="get_report",
        title="A report and its findings",
        description=(
            "One report: its write-up as the board will read it (blocks), and its findings, "
            "undecided first, each with its id for decide_finding, its words, what's been "
            "decided (status), any explanation found and its source, context an editor "
            "added, what became of it last time, and the choices it has now; and the "
            "steps taken so far (turns). Without report_id, the newest. "
            "The figures are worked out by the portal; only its owner and editors see it."
        ),
        run=_report,
        properties={"report_id": {"type": "integer"}},
        allowed=_can(Perm.REPORTS),
    ),
    Tool(
        name="decide_finding",
        title="Decide a finding",
        description=(
            "Decide one finding of a report, as the person signed in, like its buttons on "
            "the report page. action: todo (a todo on the duty calendar: title, details, "
            "owner and due default to the finding's own words, the report's owner and two "
            "weeks out; repeat for one that repeats), duty (the same, repeat defaulting to "
            "monthly), context (what the report should know about it, in context; empty "
            "takes it off; no owner's name or unit), reject "
            "(reason: explained, wrong or not_worth; note optional, with no owner's name, "
            "unit or address; until optional, the day it stays quiet until, a year if left "
            "out; it's raised sooner if it rises in level or grows by more than a quarter), "
            "edit (new title and details; the figures stay the portal's), undo, or retire "
            "(a rejected one: the review stops reading its note and raises it next time). "
            "remember false keeps a rejection or context to this report: next month's "
            "review doesn't learn from it. owner takes a value from "
            "the report's owner_choices. Whoever a todo is for sees its title and details. "
            "Show the person the finding and what you'll do, and get their yes, first."
        ),
        run=_decide_finding,
        properties={
            "finding_id": {"type": "integer"},
            "action": {"type": "string", "enum": list(reports.ACTIONS)},
            "title": {"type": "string", "maxLength": 300},
            "details": {"type": "string", "maxLength": 2000},
            "owner": {"type": "string"},
            "due": {"type": "string", "format": "date"},
            "repeat": {"type": "string"},
            "reason": {"type": "string", "enum": list(reports.REASONS)},
            "note": {"type": "string", "maxLength": 500},
            "until": {"type": "string", "format": "date"},
            "context": {"type": "string", "maxLength": 1000},
            "remember": {"type": "boolean", "default": True},
        },
        required=("finding_id", "action"),
        allowed=_can(Perm.REPORTS),
        scope=WRITE,
        consent="decide the findings of reports you work through: make them todos or "
        "duties, reject them, or reword them",
        hints={"destructiveHint": True},
    ),
    Tool(
        name="revise_report",
        title="Tell a report what to change",
        description=(
            "Tell a report the person works through what should change, in their own words "
            "(say), as on its page: \"insurance isn't over budget, we paid the renewal "
            'early" or "make it shorter". Hunter rewrites the write-up to answer, and a '
            "finding the words explain or settle is changed to match. undo true instead "
            "undoes the newest step taken on the report. Comes back with Hunter's reply and "
            "the new write-up. Without report_id, the newest report. No owner's name or "
            "unit in say. Nothing is sent or published."
        ),
        run=_revise_report,
        properties={
            "report_id": {"type": "integer"},
            "say": {"type": "string", "maxLength": 1000},
            "undo": {"type": "boolean", "default": False},
        },
        allowed=_can(Perm.REPORTS),
        scope=WRITE,
        consent="tell reports you work through what to change, and have them rewritten",
        hints={"destructiveHint": False},
    ),
    Tool(
        name="update_report_draft",
        title="Change a report's draft",
        description=(
            "Change the draft of a report the person edits: refresh true rebuilds its words "
            "from the findings as they stand (force true replaces changes made by hand), "
            "text replaces its words, owner_note (the report's owner only) is the note "
            "that ends it, word for word. Nothing is sent or published."
        ),
        run=_report_draft,
        properties={
            "report_id": {"type": "integer"},
            "refresh": {"type": "boolean", "default": False},
            "force": {"type": "boolean", "default": False},
            "text": {"type": "string", "maxLength": 20000},
            "owner_note": {"type": "string", "maxLength": 2000},
        },
        required=("report_id",),
        allowed=_can(Perm.REPORTS),
        scope=WRITE,
        consent="change, publish and share the reports you own or edit",
        hints={"destructiveHint": True},
    ),
    Tool(
        name="publish_report",
        title="Publish a report",
        description=(
            "Publish the draft of a report the person owns as its next version, kept as it "
            "is. It sends nothing. visibility, if given first, sets who besides its editors "
            "can read it on the portal (editors, board, or board_management where allowed). "
            "Show the person the draft and who will see it, and get their yes, first."
        ),
        run=_publish_report,
        properties={
            "report_id": {"type": "integer"},
            "visibility": {"type": "string", "enum": ["editors", "board", "board_management"]},
        },
        required=("report_id",),
        allowed=_can(Perm.REPORTS),
        scope=WRITE,
    ),
    Tool(
        name="set_report_visibility",
        title="Who can read a report",
        description=(
            "Set who besides its owner and editors can read a report's published version: "
            "editors (nobody else), board, or board_management (only for a report with "
            "nothing board-only in it). The person must own the report. Sends nothing."
        ),
        run=_report_visibility,
        properties={
            "report_id": {"type": "integer"},
            "visibility": {"type": "string", "enum": ["editors", "board", "board_management"]},
        },
        required=("report_id", "visibility"),
        allowed=_can(Perm.REPORTS),
        scope=WRITE,
    ),
    Tool(
        name="share_report",
        title="Email a report",
        description=(
            "Email the newest published version of a report the person owns to a group on "
            "the portal: board, an office (like office:treasurer) or management where "
            "allowed (the report's share_choices). Version 1 goes whole; a later version "
            "goes as what changed. It reaches everyone in that group: name the group and "
            "how many people it reaches, and get the person's yes, first."
        ),
        run=_share_report,
        properties={"report_id": {"type": "integer"}, "group": {"type": "string"}},
        required=("report_id", "group"),
        allowed=_can(Perm.REPORTS),
        scope=WRITE,
        hints={"openWorldHint": True},
    ),
    Tool(
        name="list_automations",
        title="Automations",
        description=(
            "The automations the board and management wrote in plain words: each one's own "
            "words, the card it runs by (whose mail it watches, the test an email must pass, "
            "what the note to management asks, and its approval step: whether what it sends "
            "to management waits for a board member's yes), whether it's on, paused or off, "
            "and what it "
            "did with the last ten emails it looked at. Also the forwards waiting for a board "
            "member's approval. change_automation changes one's words and "
            "set_automation_status turns one on, pauses it or turns it off."
        ),
        run=_automations,
        allowed=_can(Perm.AUTOMATIONS_MANAGE),
    ),
    Tool(
        name="change_automation",
        title="Change an automation's words",
        description=(
            "Change what an automation does by giving its whole new words (wrote), as on its "
            "page: the portal reads them into a new card with the same checks the page uses, "
            "and who may change it is the same. A starter's words change its settings. Any "
            "other one that was on goes back to a draft, so its new card is checked before it "
            "runs again: turn it back on with set_automation_status. Comes back with the new "
            "card. Start from its current words in list_automations, show the person the "
            "change, and get their yes, first."
        ),
        run=_change_automation,
        properties={
            "automation_id": {"type": "integer"},
            "wrote": {"type": "string", "maxLength": 4000},
        },
        required=("automation_id", "wrote"),
        allowed=_can(Perm.AUTOMATIONS_MANAGE),
        scope=WRITE,
        consent="change what an automation does",
        hints={"openWorldHint": False},
    ),
    Tool(
        name="set_automation_status",
        title="Turn an automation on, pause it or turn it off",
        description=(
            "Set an automation (by its id from list_automations) to on, paused or off, as its "
            "page's buttons do. Turning one on approves the card it now has, so it runs on its "
            "schedule and emails whoever it reaches. Show the person its card and who it "
            "emails, and get their yes, first."
        ),
        run=_set_automation_status,
        properties={
            "automation_id": {"type": "integer"},
            "status": {"type": "string", "enum": ["on", "paused", "off"]},
        },
        required=("automation_id", "status"),
        allowed=_can(Perm.AUTOMATIONS_MANAGE),
        scope=WRITE,
        consent="turn an automation on, pause it or turn it off",
        hints={"openWorldHint": True},
    ),
    Tool(
        name="accept_held_mail",
        title="Accept mail the portal couldn't verify",
        description=(
            "Accept one email listed under mail_not_verified in list_automations (by its "
            "id): mail from someone on the People page that didn't prove it came from them, "
            "so the portal didn't read it. The portal then reads it as real. Board only. "
            "Tell the person who it's from and its subject, and get their yes, first."
        ),
        run=_accept_held_mail,
        properties={"held_id": {"type": "integer"}},
        required=("held_id",),
        allowed=_can(Perm.AUTOMATIONS_APPROVE),
        scope=WRITE,
        consent="accept an email the portal couldn't verify, so the portal reads it",
        hints={"openWorldHint": False},
    ),
    Tool(
        name="check_mail_now",
        title="Check mail now",
        description=(
            "Do now what the portal does each hour with mail: read the board's inbox, read "
            "any monthly reports that came, and run the automations that are due, which may "
            "email the people they reach. It starts and returns; results show in "
            "list_automations after a minute or two."
        ),
        run=_check_mail_now,
        allowed=_can(Perm.AUTOMATIONS_MANAGE),
        scope=WRITE,
        consent="read the board's inbox now and run the automations that are due",
        hints={"openWorldHint": True},
    ),
    Tool(
        name="run_automation_now",
        title="Run an automation now",
        description=(
            "Run one scheduled automation (by its id from list_automations) once now, as if "
            "it were due, after reading the inbox and any reports that came. It emails the "
            "people it reaches for real; its schedule is unchanged. Tell the person which "
            "automation and who it emails, and get their yes, before calling this."
        ),
        run=_run_automation_now,
        properties={"automation_id": {"type": "integer"}},
        required=("automation_id",),
        allowed=_can(Perm.AUTOMATIONS_MANAGE),
        scope=WRITE,
        consent="run a scheduled automation now, which emails the people it reaches",
        hints={"openWorldHint": True},
    ),
    Tool(
        name="preview_weekly_review",
        title="Preview the weekly review",
        description=(
            "Run this week's weekly review now and show what it would email, to whom: each "
            "board member's and management's next actions, with the duty_id and due date or "
            "action_item_id of each item to close it. Action items it finds in documents "
            "and email are saved, as the weekly run saves them. With email_me, the person "
            "signed in gets a copy of each email, with links that work for them; no one "
            "else gets anything. role keeps only the emails to board, management or admin. "
            "With items false, each email comes back with its counts only (todos from the "
            "calendar, and inferred ones, which include what homeowners raised), and what "
            "it says stays in the email. The real review still goes out once a week on its "
            "own."
        ),
        run=_preview_review,
        properties={
            "role": {"type": "string", "enum": list(weekly_review.ROLES)},
            "email_me": {"type": "boolean", "default": False},
            "items": {"type": "boolean", "default": True},
        },
        allowed=_can(Perm.WEEKLY_REVIEW),
        scope=WRITE,
        consent="run the weekly review to see what it would send, saving the action items "
        "it finds, and email you a copy",
    ),
    Tool(
        name="list_reading_guides",
        title="Reading guides",
        description=(
            "How the portal reads the HOA's adopted budget, recorded once and confirmed by "
            "the board so every month reads it the same way: each guide's id for "
            "get_reading_guide, its status (drafting, draft, confirmed, replaced, failed), "
            "the years it covers and how many things don't check out; and the board's "
            "budget documents a guide can be drafted from (draft_reading_guide)."
        ),
        run=_reading_guides,
        allowed=_can(Perm.READING_GUIDES),
    ),
    Tool(
        name="get_reading_guide",
        title="A reading guide",
        description=(
            "One reading guide: its columns (each heading, the year it's for and whether "
            "it's a budget), its lines (id, section, name, kind: income, expense, reserve "
            "or capital, amounts by column heading, the page and row it came from), the "
            "totals the budget prints (id, kind, amounts), the notes on how to read it, and "
            "the problems the portal's checks found: a figure the document doesn't print, "
            "or lines that don't add up to a printed total. An account map instead has "
            "entries (id, report_line, the manager's annual budget for it, budget_lines, "
            "note) and groups: the budget lines compared together, their annual total, "
            "the report lines against them and whether the manager's budget agrees."
        ),
        run=_reading_guide,
        properties={"guide_id": {"type": "integer"}},
        required=("guide_id",),
        allowed=_can(Perm.READING_GUIDES),
    ),
    Tool(
        name="draft_reading_guide",
        title="Draft a reading guide",
        description=(
            "Have the portal draft a reading guide. kind budget (the default): how to read "
            "one of the board's budget documents (document_id from list_reading_guides). "
            "kind account_map: which of the manager's report lines go with which budget "
            "lines, against the confirmed budget guide and the reports read so far (no "
            "document_id). A stronger model drafts it in the background in a minute or "
            "two; it stays a draft until the board confirms it, and nothing reads it "
            "before then. Tell the person what it drafts, and get their yes, first."
        ),
        run=_draft_reading_guide,
        properties={
            "document_id": {"type": "integer"},
            "kind": {"type": "string", "enum": ["budget", "account_map"], "default": "budget"},
        },
        allowed=_can(Perm.READING_GUIDES),
        scope=WRITE,
        consent="draft how the portal reads the HOA's budget documents",
    ),
    Tool(
        name="edit_reading_guide",
        title="Change a reading guide",
        description=(
            "Change a reading guide. Each change: what column (heading; year, role), line "
            "(id; name, section, kind, column + amount, remove), total (id; kind, section, "
            "column + amount, remove), add_line (name, section, kind, column + amount) or "
            "notes (notes, the whole list); on an account map, entry (id; lines, the "
            "budget line names it's compared against, empty for none; note; remove) or "
            "add_entry (name, the report line; lines; note). A confirmed guide's change "
            "becomes its next "
            "draft version, confirmed in turn. Comes back with the problems the checks "
            "still find. Show the person the change, and get their yes, first."
        ),
        run=_edit_reading_guide,
        properties={
            "guide_id": {"type": "integer"},
            "changes": {"type": "array", "items": {"type": "object"}},
        },
        required=("guide_id", "changes"),
        allowed=_can(Perm.READING_GUIDES),
        scope=WRITE,
        consent="change how the portal reads the HOA's budget",
    ),
    Tool(
        name="confirm_reading_guide",
        title="Confirm a reading guide",
        description=(
            "Confirm a draft reading guide as the board's reading of the budget: the "
            "monthly finance review reads the budget this way from then on, for each year "
            "it covers, and it replaces the guide confirmed before for those years. With "
            "problems still showing, only with anyway true. Show the person the guide and "
            "what's left to check, and get their yes, first."
        ),
        run=_confirm_reading_guide,
        properties={"guide_id": {"type": "integer"}, "anyway": {"type": "boolean"}},
        required=("guide_id",),
        allowed=_can(Perm.READING_GUIDES),
        scope=WRITE,
        consent="confirm how the portal reads the HOA's budget",
        hints={"destructiveHint": True},
    ),
)

BY_NAME = {t.name: t for t in TOOLS}


def available(actor: Actor, scopes: frozenset[str]) -> list[Tool]:
    return [t for t in TOOLS if t.usable(actor, scopes)]


def changes_for(actor: Actor) -> list[Tool]:
    """The changes this person could let an app make: what the consent page offers."""
    return [t for t in TOOLS if t.scope == WRITE and t.consent and t.allowed(actor)]
