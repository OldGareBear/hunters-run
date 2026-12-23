"""Findings: what a report raises, and what its editors decide about each one.

A finding is worked out by code (the finance checks are the first to raise them) and
kept on the report the automation keeps (app/services/reports.py). People decide what
becomes of it; code owns its figures.

- Open: raised and waiting for a decision. Explained: the explanation step found a cited
  reason, so it reads as FYI (an editor can still raise it).
- Todo: made a one-time duty with an owner and a due date. Duty: made a repeating one.
  Both are ordinary duties, so they come up in the weekly email like any other.
- Rejected: with one of three reasons (already explained, the numbers are wrong, not worth
  raising) and an optional note. Owners' names, units and addresses can't go in a note.
- Resolved: the next report didn't raise it.

The same finding next time: `key` is the automation's kind of finding and its subject,
with no date (code's own id with any trailing date cut), so a finding raised again links
to the one before and says what became of it: a todo that's still open stays a todo; a
todo marked done that didn't fix it is raised again with that fact. (Holding a rejected
finding quiet until it gets worse comes with board notes, in the next slice.)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Duty, DutyInstance, Finding, Report, User
from app.services import duties as duty_service
from app.services import explanations

OPEN, EXPLAINED, TODO, DUTY, REJECTED, RESOLVED = (
    "open",
    "explained",
    "todo",
    "duty",
    "rejected",
    "resolved",
)
STATES = (OPEN, EXPLAINED, TODO, DUTY, REJECTED, RESOLVED)
UNDECIDED = (OPEN, EXPLAINED)
REASONS: dict[str, str] = {
    "explained": "Already explained",
    "wrong": "The numbers are wrong",
    "not_worth": "Not worth raising",
}
LEVELS = {"now": "Needs you", "ask": "For management", "info": "FYI"}
MAX_NOTE = 500
MAX_TITLE = 300
MAX_DETAIL = 2_000
TODO_DAYS = 14

_TRAILING_DATE = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_AMOUNT = re.compile(r"-?\$\s?(\d[\d,]*(?:\.\d+)?)")


class FindingError(ValueError):
    """What to fix, in plain words."""


def key_of(fid: str) -> str:
    """The finding's identity across months: code's id with any trailing date cut
    ("transfer-unseen-2026-10-15" is "transfer-unseen")."""
    return _TRAILING_DATE.sub("", fid.strip())[:200]


def amount_of(text: str) -> float | None:
    """The first dollar amount in a finding's words, to compare it month to month."""
    m = _AMOUNT.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def shown_title(f: Finding) -> str:
    return f.edited_title or f.title


def shown_detail(f: Finding) -> str:
    return f.edited_detail if f.edited_title or f.edited_detail else f.detail


def _undecided_state(explanation: dict | None) -> str:
    return EXPLAINED if (explanation or {}).get("status") == "explained" else OPEN


def _duty_done(db: Session, duty: Duty | None) -> date | None:
    """When a one-time duty was marked done, if it was."""
    if duty is None:
        return None
    row = db.scalar(select(DutyInstance).where(DutyInstance.duty_id == duty.id))
    return row.completed_at.date() if row is not None else None


def _carry(db: Session, f: Finding, prev: Finding) -> None:
    """What the finding before it with the same key became, carried onto this one."""
    f.carried_from_id = prev.id
    before = prev.report.title if prev.report else "the report before"
    duty = db.get(Duty, prev.duty_id) if prev.duty_id else None
    if prev.state == TODO and duty is not None:
        done = _duty_done(db, duty)
        if done is None:
            f.state, f.duty_id = TODO, duty.id
            f.history = f'Still open: the todo "{duty.title}", made from {before}.'
        else:
            f.history = (
                f'The todo "{duty.title}" was marked done on {done:%B %-d}, '
                "but this report still raises it."
            )
    elif prev.state == DUTY and duty is not None:
        f.state, f.duty_id = DUTY, duty.id
        f.history = f'A duty since {before}: "{duty.title}".'
    elif prev.state == REJECTED:
        why = REASONS.get(prev.reject_reason, "Rejected")
        f.history = f"Rejected in {before}: {why}." + (f" {prev.note}" if prev.note else "")
    elif prev.history and prev.state in UNDECIDED:
        f.history = prev.history


def raise_for(db: Session, report: Report, flags: list[dict]) -> None:
    """Put code's findings (each {id, level, title, detail, explanation?}) on the report.
    A finding it already holds keeps its decision and takes the new words; a new one
    carries forward what became of the same finding in the report before; one the report
    before raised that isn't raised now is resolved."""
    held = {f.key: f for f in report.findings}
    prior = db.scalar(
        select(Report)
        .where(
            Report.automation_id == report.automation_id,
            Report.id != report.id,
            Report.created_at <= (report.created_at or utcnow()),
        )
        .order_by(Report.created_at.desc(), Report.id.desc())
    )
    prior_by_key = {f.key: f for f in prior.findings} if prior is not None else {}
    keys = []
    for i, flag in enumerate(flags):
        key = key_of(str(flag.get("id", "")))
        if not key or key in keys:
            continue
        keys.append(key)
        explanation = dict(flag.get("explanation") or {})
        title = str(flag.get("title", ""))[:MAX_TITLE]
        f = held.get(key)
        new = f is None
        if new:
            f = Finding(
                report=report, automation_id=report.automation_id, key=key,
                state=_undecided_state(explanation),
            )  # fmt: skip
        elif f.state in UNDECIDED and f.decided_at is None:
            f.state = _undecided_state(explanation)
        f.position = i
        f.level = flag.get("level") if flag.get("level") in LEVELS else "info"
        f.title = title
        f.detail = str(flag.get("detail", ""))[:MAX_DETAIL]
        f.amount = amount_of(title)
        f.explanation = explanation
        if new:
            db.add(f)
            if key in prior_by_key:
                _carry(db, f, prior_by_key[key])
    for key, prev in prior_by_key.items():
        if key not in keys and prev.state in UNDECIDED:
            prev.state = RESOLVED
            prev.history = f"Not raised in {report.title}."
    db.flush()


# --- Decisions ---------------------------------------------------------------------------


@dataclass
class TodoFields:
    title: str
    details: str
    owner: str
    due: date
    repeat: str = "none"


def default_owner(f: Finding) -> str:
    """Who a todo made from it is for: management for a question to management, the
    board for the rest. Never one person unless an editor picks them."""
    return "management" if f.level == "ask" else "board"


def default_todo(f: Finding, today: date) -> TodoFields:
    return TodoFields(
        title=shown_title(f)[:200], details=shown_detail(f), owner=default_owner(f),
        due=today + timedelta(days=TODO_DAYS),
    )  # fmt: skip


def _decided(f: Finding, by: User | None) -> None:
    f.decided_by_id = by.id if by else None
    f.decided_at = utcnow()


def _require_undecided(f: Finding) -> None:
    if f.state not in UNDECIDED:
        raise FindingError("That finding has been decided already. Undo it first to change it.")


def make_duty(db: Session, f: Finding, by: User | None, fields: TodoFields) -> Duty:
    """Make the finding a todo (repeat "none") or a duty that repeats: an ordinary duty
    on the calendar, with the owner and wording the editor chose."""
    _require_undecided(f)
    title = " ".join(fields.title.split())[:200]
    if not title:
        raise FindingError("Give it a title.")
    if fields.repeat not in duty_service.REPEATS:
        raise FindingError("Pick how often it repeats.")
    if fields.owner not in duty_service.assignee_choices(db).values():
        raise FindingError("Pick who it's for.")
    source = f.report.title if f.report else "a report"
    details = fields.details.strip()[:4_800]
    details = f"{details}\n\nFrom {source}." if details else f"From {source}."
    try:
        duty = duty_service.save(
            db,
            duty_service.DutyFields(
                title=title, details=details, owners=[fields.owner], first_due=fields.due,
                repeat=fields.repeat,
            ),
            by=by,
        )  # fmt: skip
    except duty_service.DutyError as exc:
        raise FindingError(str(exc)) from None
    db.flush()
    f.state = TODO if fields.repeat == "none" else DUTY
    f.duty_id = duty.id
    _decided(f, by)
    return duty


def reject(db: Session, f: Finding, by: User | None, reason: str, note: str = "") -> None:
    _require_undecided(f)
    if reason not in REASONS:
        raise FindingError(
            "Pick why: already explained, the numbers are wrong, or not worth raising."
        )
    note = " ".join(note.split())
    if len(note) > MAX_NOTE:
        raise FindingError(f"Keep the note to {MAX_NOTE} characters.")
    if note and " ".join(explanations.scrub(note, explanations.owner_names(db)).split()) != note:
        raise FindingError(
            "Leave owners' names, units, addresses and phone numbers out of the note. "
            'Say "an owner" instead.'
        )
    f.state, f.reject_reason, f.note = REJECTED, reason, note
    _decided(f, by)


def edit(f: Finding, title: str, detail: str) -> None:
    """Change how the finding reads, whatever its state. Its figures stay code's."""
    title = " ".join(title.split())[:MAX_TITLE]
    detail = detail.strip()[:MAX_DETAIL]
    if not title:
        raise FindingError("Give it a title.")
    f.edited_title = "" if title == f.title and detail == f.detail else title
    f.edited_detail = "" if not f.edited_title else detail


def still_raise(f: Finding, by: User | None) -> None:
    """An explained finding raised anyway: the reason found doesn't settle it."""
    if f.state != EXPLAINED:
        raise FindingError("Only an explained finding can be raised again.")
    f.state = OPEN
    _decided(f, by)


def undo(db: Session, f: Finding, by: User | None) -> None:
    """Back to undecided. A todo or duty made from it goes too, unless it's been marked
    done (then it stays on the Duties page, where it can be removed)."""
    if f.state == RESOLVED:
        raise FindingError("A resolved finding has nothing to undo.")
    if f.state in (TODO, DUTY) and f.duty_id:
        duty = db.get(Duty, f.duty_id)
        carried = db.scalar(select(Finding).where(Finding.duty_id == f.duty_id, Finding.id != f.id))
        if duty is not None and carried is None:
            if _duty_done(db, duty) is not None:
                raise FindingError(
                    "Its todo has been marked done, so it stays. Remove it on the Duties page."
                )
            db.delete(duty)
    f.state = _undecided_state(f.explanation)
    f.reject_reason, f.note, f.duty_id = "", "", None
    f.decided_by_id = f.decided_at = None
