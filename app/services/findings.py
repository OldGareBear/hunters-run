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
finding quiet: below.)

A rejection holds: in later reports the same finding is kept quiet (held, shown only in
a collapsed "settled earlier" line) while its level is no higher than when it was
rejected, its amount hasn't grown by more than GROWTH, and the rejection hasn't run out
(HOLD_DAYS, or a day the editor picks). When it gets worse it's raised again, saying why.

An "already explained" note is evidence for that one finding, never an instruction: the
explanation step reads it as a passage for the finding with the same key, quoted and
checked like any other (calculate.explanations). At most MAX_NOTES are live per
automation, and any editor can retire one, which also ends its hold.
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
# Findings about the portal's own reading of what it read, not about the community: a
# budget it couldn't read, a report whose units don't add up. They stay on the report for
# its owner, and a write-up for the board leaves them out. Any automation's checks may
# raise these keys.
PORTAL_NOTES = ("units-unread", "budget-read", "budget-guide", "account-map", "adds-up")


def is_portal_note(f: Finding) -> bool:
    return f.key in PORTAL_NOTES


MAX_NOTE = 500
MAX_CONTEXT = 1_000
MAX_NOTES = 40
HOLD_DAYS = 365
GROWTH = 0.25
LEVEL_RANK = {"info": 0, "ask": 1, "now": 2}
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
        said = f"{why}." + (f" {prev.note}" if prev.note else "")
        worse = getting_worse(prev, f.level, f.amount, today=duty_service.local_today())
        if worse is None:
            f.state, f.held = REJECTED, True
            f.reject_reason, f.note = prev.reject_reason, prev.note
            f.hold_until, f.rejected_on = prev.hold_until, prev.rejected_on
            f.rejected_level, f.rejected_amount = prev.rejected_level, prev.rejected_amount
            f.decided_by_id, f.decided_at = prev.decided_by_id, prev.decided_at
            f.history = f"Settled in {before}: {said}"
        else:
            f.history = f"Rejected in {before}: {said} It's raised again because {worse}."
    elif prev.history and prev.state in UNDECIDED:
        f.history = prev.history
    if prev.context and prev.remember and not f.context:  # the note follows the matter
        f.context, f.remember = prev.context, True


def getting_worse(
    rejected: Finding, level: str, amount: float | None, *, today: date
) -> str | None:
    """Why a rejected finding should be raised again, in words, given how it reads now,
    or None while its rejection still holds."""
    if rejected.hold_until is not None and rejected.hold_until < today:
        return f"the rejection ran out on {rejected.hold_until:%B %-d, %Y}"
    then = LEVEL_RANK.get(rejected.rejected_level or rejected.level, 0)
    if LEVEL_RANK.get(level, 0) > then:
        return f"it now reads as {LEVELS.get(level, level).lower()}"
    was = rejected.rejected_amount
    if was and amount and abs(amount) > abs(was) * (1 + GROWTH):
        return f"it has grown from ${abs(was):,.2f} to ${abs(amount):,.2f}"
    return None


def settled(db: Session, flags: list[dict]) -> dict[str, str]:
    """Flags the board rejected earlier whose rejection still holds, by flag id, with
    why in a few words: what an automation reading them treats as FYI, not raised."""
    today = duty_service.local_today()
    out = {}
    for flag in flags:
        key = key_of(str(flag.get("id", "")))
        latest = db.scalar(
            select(Finding)
            .where(Finding.key == key)
            .order_by(Finding.created_at.desc(), Finding.id.desc())
        )
        if latest is None or latest.state != REJECTED:
            continue
        level = flag.get("level", "info")
        if getting_worse(latest, level, amount_of(str(flag.get("title", ""))), today=today):
            continue
        why = REASONS.get(latest.reject_reason, "Rejected")
        out[flag["id"]] = f"{why}" + (f": {latest.note}" if latest.note else "")
    return out


def subjects_of(flag: dict) -> list[str]:
    """What a finding is about, as code names the things themselves."""
    return [str(x)[:200] for x in (flag.get("subjects") or []) if str(x).strip()][:20]


def _same_matter(subjects: list[str], other: Finding) -> bool:
    return bool(subjects) and bool(set(subjects) & set(other.subjects or []))


def has_board_words(f: Finding) -> bool:
    """Whether the board said something on it: a decision, a note or context."""
    return bool(f.context or f.note or f.decided_at is not None)


NOT_RAISED_AGAIN = "Not raised when the report was run again."
MOVED = "Moved to "


def _move(f: Finding, mine: Finding) -> None:
    """A finding on this report that the checks now name differently: what the board
    decided and said moves to the new one, and the old one says where it went."""
    for name in (
        "state", "reject_reason", "note", "edited_title", "edited_detail", "duty_id",
        "hold_until", "rejected_on", "rejected_level", "rejected_amount", "held",
        "decided_by_id", "decided_at", "context", "remember",
    ):  # fmt: skip
        setattr(f, name, getattr(mine, name))
    if f.state == RESOLVED:
        f.state = OPEN
    f.history = f'Carried over from "{shown_title(mine)}" when the checks changed how they name it.'
    mine.state, mine.history = RESOLVED, f"{MOVED}{f.title}"
    mine.context, mine.duty_id = "", None  # it lives on the new finding now


def stranded(report: Report) -> list[Finding]:
    """Findings on this report with the board's words on them that a run of the same
    month stopped raising and that nothing took over: a note the checks left behind."""
    # A finding the board took out needs no looking over when it stops being raised.
    return [
        f
        for f in report.findings
        if f.history == NOT_RAISED_AGAIN and has_board_words(f) and f.state != REJECTED
    ]


def _auto_resolved(f: Finding) -> bool:
    """Resolved by a run that didn't raise it, not by anyone's decision."""
    return (
        f.state == RESOLVED and f.decided_at is None and (f.history or "").startswith("Not raised")
    )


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
            Report.replaced_by_id.is_(None),
            Report.created_at <= (report.created_at or utcnow()),
        )
        .order_by(Report.created_at.desc(), Report.id.desc())
    )
    prior_by_key = {f.key: f for f in prior.findings} if prior is not None else {}
    raised_keys = {key_of(str(x.get("id", ""))) for x in flags}
    # What a new name could be about: this report's findings no longer raised (a rerun
    # after the checks changed), then last report's (a finding that changed its name
    # with the month, as over budget becomes ahead of it).
    mine_gone = [f for k, f in held.items() if k not in raised_keys]
    prior_gone = [f for k, f in prior_by_key.items() if k not in raised_keys]
    used: set[int] = set()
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
        elif f.decided_at is None and (f.state in UNDECIDED or _auto_resolved(f)):
            if _auto_resolved(f):  # a run that missed it resolved it; raised again, it reopens
                f.history = ""
            f.state = _undecided_state(explanation)
        f.position = i
        f.level = flag.get("level") if flag.get("level") in LEVELS else "info"
        f.title = title
        f.detail = str(flag.get("detail", ""))[:MAX_DETAIL]
        f.amount = amount_of(title)
        f.explanation = explanation
        subjects = subjects_of(flag)
        f.subjects = subjects
        if new:
            db.add(f)
            mine = next(
                (m for m in mine_gone if m.id not in used and _same_matter(subjects, m)), None
            )
            if mine is not None and has_board_words(mine):
                used.add(mine.id)
                _move(f, mine)
            elif key in prior_by_key:
                _carry(db, f, prior_by_key[key])
            else:
                prev = next(
                    (p for p in prior_gone if p.id not in used and _same_matter(subjects, p)),
                    None,
                )
                if prev is not None:
                    used.add(prev.id)
                    _carry(db, f, prev)
    for key, prev in prior_by_key.items():
        if key not in keys and prev.state in UNDECIDED:
            prev.state = RESOLVED
            prev.history = f"Not raised in {report.title}."
        elif (
            key in keys
            and prev.history == f"Not raised in {report.title}."
            and _auto_resolved(prev)
        ):  # an earlier run of this report missed it; raised now, it's open again there too
            prev.state, prev.history = _undecided_state(dict(prev.explanation or {})), ""
    for key, mine in held.items():  # run again for the same occurrence: what's gone resolves
        if key in keys or (mine.history or "").startswith(MOVED):
            continue
        if mine.state in UNDECIDED:
            mine.state = RESOLVED
            mine.history = NOT_RAISED_AGAIN
        elif has_board_words(mine):  # decided, kept as decided, and shown as left behind
            mine.history = NOT_RAISED_AGAIN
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
    """Who a todo made from it is for: the report's owner, who answers for every finding
    in it, even one whose next step is asking management. Never one person unless an
    editor picks them."""
    return (f.report.owner if f.report and f.report.owner else "") or "board"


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


def live_notes(db: Session, automation_id: int | None = None) -> list[Finding]:
    """The board's "already explained" notes still in force, newest per finding key."""
    today = duty_service.local_today()
    q = select(Finding).where(
        Finding.state == REJECTED,
        Finding.reject_reason == "explained",
        Finding.note != "",
        Finding.held.is_(False),
        Finding.remember.is_(True),
    )
    if automation_id is not None:
        q = q.where(Finding.automation_id == automation_id)
    out: dict[tuple, Finding] = {}
    for f in db.scalars(q.order_by(Finding.decided_at.desc(), Finding.id.desc())):
        if f.hold_until is not None and f.hold_until < today:
            continue
        out.setdefault((f.automation_id, f.key), f)
    return list(out.values())


def reported_wrong(db: Session, automation_id: int) -> list[Finding]:
    """Findings the board said the numbers were wrong on, newest per key: what only a
    change to the calculations fixes."""
    out: dict[str, Finding] = {}
    for f in db.scalars(
        select(Finding)
        .where(
            Finding.automation_id == automation_id,
            Finding.state == REJECTED,
            Finding.reject_reason == "wrong",
            Finding.held.is_(False),
        )
        .order_by(Finding.decided_at.desc(), Finding.id.desc())
    ):
        out.setdefault(f.key, f)
    return list(out.values())


def context_notes(db: Session) -> list[Finding]:
    """Findings an editor added context to, newest per automation and key."""
    out: dict[tuple, Finding] = {}
    q = select(Finding).where(
        Finding.context != "", Finding.held.is_(False), Finding.remember.is_(True)
    )
    for f in db.scalars(q.order_by(Finding.created_at.desc(), Finding.id.desc())):
        out.setdefault((f.automation_id, f.key), f)
    return list(out.values())


@dataclass(frozen=True)
class BoardNote:
    """Something the board said about a finding, for a later run to read."""

    key: str
    said_on: date | None
    text: str
    source: str  # which report it was said on


def notes_by_key(db: Session) -> dict[str, list[BoardNote]]:
    """What the board has said by finding key, for the explanation step: the notes on
    live "already explained" rejections, then context editors added."""
    out: dict[str, list[BoardNote]] = {}
    for f in live_notes(db):
        out.setdefault(f.key, []).append(_board_note(f, f.note, f.rejected_on))
    for f in context_notes(db):
        said = f.decided_at.date() if f.decided_at else f.created_at.date()
        out.setdefault(f.key, []).append(_board_note(f, f.context, said))
    return out


def _board_note(f: Finding, text: str, said_on: date | None) -> BoardNote:
    return BoardNote(f.key, said_on, text, f.report.title if f.report else "an earlier report")


def retire(db: Session, f: Finding) -> None:
    """Stop using a rejection's note, and end its hold: the finding is raised again the
    next time it comes up."""
    if f.state != REJECTED:
        raise FindingError("Only a rejected finding's note can be retired.")
    yesterday = duty_service.local_today() - timedelta(days=1)
    for row in db.scalars(
        select(Finding).where(
            Finding.automation_id == f.automation_id,
            Finding.key == f.key,
            Finding.state == REJECTED,
        )
    ):
        row.hold_until = yesterday


def board_words(db: Session, text: str, limit: int, what: str) -> str:
    """An editor's own words for later runs to read: one line, within `limit`, with no
    owner's name, unit, address or phone number (the model never sees those)."""
    text = " ".join(text.split())
    if len(text) > limit:
        raise FindingError(f"Keep {what} to {limit} characters.")
    if text and " ".join(explanations.scrub(text, explanations.owner_names(db)).split()) != text:
        raise FindingError(
            f"Leave owners' names, units, addresses and phone numbers out of {what}. "
            'Say "an owner" instead.'
        )
    return text


def add_context(db: Session, f: Finding, text: str, *, remember: bool = True) -> None:
    """What an editor knows that the finding doesn't say. It stays with the finding
    whatever's decided about it: the write-up works it in, and, if it's to be
    remembered, later runs read it as the board's own explanation. Empty text takes it
    off."""
    if f.state == RESOLVED:
        raise FindingError("That finding has been resolved.")
    f.context = board_words(db, text, MAX_CONTEXT, "the context")
    f.remember = remember


def keep_to_this_report(f: Finding, today: date) -> None:
    """What was said about the finding holds for this report only: later runs don't read
    its note or context, and its rejection holds nothing quiet after this report."""
    f.remember = False
    if f.state == REJECTED:
        f.hold_until = today - timedelta(days=1)


def remember_it(f: Finding) -> None:
    """Undo keep_to_this_report: later runs learn from it again."""
    f.remember = True
    if f.state == REJECTED and f.rejected_on and (f.hold_until or f.rejected_on) <= f.rejected_on:
        f.hold_until = f.rejected_on + timedelta(days=HOLD_DAYS)


def reject(
    db: Session,
    f: Finding,
    by: User | None,
    reason: str,
    note: str = "",
    until: date | None = None,
    *,
    remember: bool = True,
) -> None:
    _require_undecided(f)
    if reason not in REASONS:
        raise FindingError(
            "Pick why: already explained, the numbers are wrong, or not worth raising."
        )
    note = board_words(db, note, MAX_NOTE, "the note")
    today = duty_service.local_today()
    if until is not None and until <= today:
        raise FindingError("Pick a day after today for the rejection to hold until.")
    if reason == "explained" and note:
        others = {n.key for n in live_notes(db, f.automation_id)} - {f.key}
        if len(others) >= MAX_NOTES:
            raise FindingError(
                f"This automation already has {MAX_NOTES} notes in force. Retire one first."
            )
    f.state, f.reject_reason, f.note = REJECTED, reason, note
    f.hold_until = until or today + timedelta(days=HOLD_DAYS)
    f.rejected_on, f.rejected_level, f.rejected_amount = today, f.level, f.amount
    f.held = False
    f.remember = True
    _decided(f, by)
    if not remember:
        keep_to_this_report(f, today)


def edit(f: Finding, title: str, detail: str) -> None:
    """Change how the finding reads, whatever its state. Its figures stay code's."""
    title = " ".join(title.split())[:MAX_TITLE]
    detail = detail.strip()[:MAX_DETAIL]
    if not title:
        raise FindingError("Give it a title.")
    f.edited_title = "" if title == f.title and detail == f.detail else title
    f.edited_detail = "" if not f.edited_title else detail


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
    f.hold_until = f.rejected_on = f.rejected_amount = None
    f.rejected_level, f.held = "", False
    f.decided_by_id = f.decided_at = None
