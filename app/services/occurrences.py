"""Occurrences: one due date of a job, and the runway that leads up to it.

A job is a duty that isn't a step: the budget, the monthly newsletter. An occurrence is
one of its due dates (the 2027 budget, the March newsletter), named by the job and that
due date, its deadline. Each step of the job has its own date in the occurrence
(`date_of`), worked back from the deadline, so the runway is the job's duties in date
order, each with what Hunter prepared for that date (its runs and their packets) and
what people added (OccurrenceFile).

The occurrence is where Hunter's prep and the board's own work meet:

- a board member adds a file to it (the board's edited spreadsheet), board only;
- an automation that works for the board reads those files when it runs for a later
  step, and one whose skill builds on last year (the budget) also reads the previous
  occurrence: its files and what the board actually sent (`readings`);
- the board can file one among the documents when it chooses.

A run whose emails reach anyone but the board (the newsletter, to the duty's people)
never reads the board's files, so nothing board-only can slip into it.

These are plain rules on the business objects: no web request, no commit. The use cases
in app/usecases/runway.py check who may do what, record it and commit.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, undefer

from app.config import get_settings
from app.db import utcnow
from app.ingest import extract
from app.models import Automation, Duty, HeadStart, HeadStartItem, OccurrenceFile, User
from app.services import duties as duty_service
from app.services import duty_automations as automations
from app.services import duty_steps
from app.services import duty_triggers as triggers
from app.services.helpers import skills

MAX_MB = 4  # Lambda takes at most 6 MB per request, and a file arrives base64-encoded.
MAX_BYTES = MAX_MB * 1024 * 1024
MAX_TEXT = 60_000  # the words kept from one file, for later steps to read
MAX_FILES = 20  # on one occurrence
EARLIER = 3  # earlier occurrences the page offers
LOOK_BACK = timedelta(days=366 * 3)


class FileError(ValueError):
    """The file can't be added; the message is for the person adding it."""


@dataclass(frozen=True)
class Occurrence:
    job: Duty
    deadline: date


def job_of(duty: Duty) -> Duty:
    return duty.parent or duty


def date_of(duty: Duty, deadline: date) -> date:
    """This duty's due date in the occurrence with this deadline."""
    return triggers.from_job(duty, deadline)


def of(duty: Duty, due: date) -> Occurrence:
    """The occurrence that this due date of the duty (a step's, or the job's) belongs to."""
    return Occurrence(job_of(duty), triggers.to_job(duty, due))


def is_deadline(job: Duty, deadline: date) -> bool:
    return next(duty_service.occurrences(job, deadline, deadline), None) == deadline


def duties_of(job: Duty, deadline: date) -> list[Duty]:
    """The job's duties in the order they come due in this occurrence: its steps, and
    the job itself on its deadline (a step dated after the deadline comes after it)."""
    found = [*duty_steps.ordered_steps(job), job]
    return sorted(found, key=lambda d: (date_of(d, deadline), d.parent_id is None, d.id))


def current(db: Session, job: Duty, today: date) -> date | None:
    """The occurrence the page opens on: the job's earliest open due date (an overdue
    one first). One just past that Hunter has already prepared and nobody has marked
    done comes first, though it's too early to count as overdue (a newsletter written
    for the 1st of a month the duty was added in). When no due date is left (a one-time
    job that's done), its last one."""
    done = duty_service.marked(db).get(job.id, {})
    nxt = duty_service.next_due(job, today, done)
    if nxt is None or nxt >= today:
        recent = duty_service.occurrences(job, today - triggers.CATCH_UP, today)
        for day in reversed(list(recent)):
            if day not in done and day != nxt and _prepared(db, job, day):
                return day
    if nxt is not None:
        return nxt
    past = list(duty_service.occurrences(job, today - LOOK_BACK, today))
    return past[-1] if past else None


def _prepared(db: Session, job: Duty, deadline: date) -> bool:
    return any(runs(db, d, date_of(d, deadline)) for d in duties_of(job, deadline))


def previous(job: Duty, deadline: date) -> date | None:
    """The occurrence before this one, if the job has one."""
    before = list(duty_service.occurrences(job, deadline - LOOK_BACK, deadline - timedelta(days=1)))
    return before[-1] if before else None


def earlier(db: Session, job: Duty, deadline: date) -> list[date]:
    """Up to EARLIER occurrences before this one that hold anything (a run, a file or a
    mark), newest first."""
    out: list[date] = []
    day = previous(job, deadline)
    tries = 0
    while day is not None and len(out) < EARLIER and tries < 24:
        if has_anything(db, job, day):
            out.append(day)
        day = previous(job, day)
        tries += 1
    return out


def has_anything(db: Session, job: Duty, deadline: date) -> bool:
    if files(db, job, deadline):
        return True
    done = duty_service.marked(db)
    for d in duties_of(job, deadline):
        due = date_of(d, deadline)
        if due in done.get(d.id, {}) or runs(db, d, due):
            return True
    return False


# --- What's on it ------------------------------------------------------------------------


def runs(db: Session, duty: Duty, due: date) -> list[HeadStart]:
    """What Hunter prepared for this duty's due date: the newest run of each automation
    (a redo replaces the one before), newest first."""
    return list(
        db.scalars(
            select(HeadStart)
            .where(
                HeadStart.duty_id == duty.id,
                HeadStart.due == due,
                HeadStart.status != "replaced",
            )
            .order_by(HeadStart.id.desc())
        )
    )


def files(db: Session, job: Duty, deadline: date) -> list[OccurrenceFile]:
    """The files people added to the occurrence, oldest first."""
    return list(
        db.scalars(
            select(OccurrenceFile)
            .where(
                OccurrenceFile.job_id == job.id,
                OccurrenceFile.deadline == deadline,
                OccurrenceFile.removed_at.is_(None),
            )
            .order_by(OccurrenceFile.id)
        )
    )


@dataclass(frozen=True)
class Plan:
    """Where an automation stands for one due date of its duty.

    kind: "ran" (`run` is its newest run), "starts" (a "due" trigger, on `day`),
    "late" (its start day passed more than the catch-up ago without a run), "after"
    (when `step` is marked done), "asked" (only when someone presses Run now),
    "paused" or "done" (the date is marked done before it ran: nothing to prepare)."""

    kind: str
    day: date | None = None
    step: str = ""
    run: HeadStart | None = None


def plan(db: Session, auto: Automation, duty: Duty, due: date, today: date) -> Plan:
    found = next((h for h in runs(db, duty, due) if h.automation_id == auto.id), None)
    if found is not None:
        return Plan("ran", (found.created_at or utcnow()).date(), run=found)
    if due in duty_service.marked(db).get(duty.id, {}):
        return Plan("done")
    if auto.status != automations.ON:
        return Plan("paused")
    trigger = auto.schedule or {}
    on = trigger.get("on")
    if on == triggers.DUE:
        start = triggers.starts_on(trigger, due)
        if start is not None and start < today - triggers.CATCH_UP:
            return Plan("late", start)
        return Plan("starts", max(start, today) if start else today)
    if on == triggers.STEP_DONE:
        return Plan("after", step=automations.step_title(db, auto))
    return Plan("asked")


# --- Files people add -------------------------------------------------------------------


def _text_of(data: bytes, content_type: str) -> str:
    try:
        pages = extract.extract_pages(data, content_type)
    except Exception:  # a file the portal can't read still keeps its place
        return ""
    return "\n".join(p.text for p in pages if p.text)[:MAX_TEXT]


def add_file(
    db: Session, occ: Occurrence, duty: Duty, filename: str, data: bytes, *, by: User | None
) -> OccurrenceFile:
    """Add a file to the occurrence, on one of its duties, keeping its words for later
    steps. Raises FileError. The caller audits and commits."""
    from app.services.doc_adding import AddError, clean_name

    if job_of(duty).id != occ.job.id:
        raise FileError("That step isn't part of this job.")
    if not data:
        raise FileError("Choose a file to add.")
    if len(data) > MAX_BYTES:
        raise FileError(f"That file is over {MAX_MB} MB. Add a smaller one.")
    if len(files(db, occ.job, occ.deadline)) >= MAX_FILES:
        raise FileError(f"This one already has {MAX_FILES} files. Remove one first.")
    try:
        name = clean_name(filename)
    except AddError as exc:
        raise FileError(str(exc)) from None
    try:
        content_type = extract.sniff_content_type(name, data, None)
    except extract.ExtractionError as exc:
        raise FileError(f"{name}: {exc}") from None
    row = OccurrenceFile(
        job_id=occ.job.id,
        deadline=occ.deadline,
        duty_id=duty.id,
        filename=name,
        content_type=content_type,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        data=data,
        text=_text_of(data, content_type),
        uploaded_by_id=by.id if by else None,
    )
    db.add(row)
    db.flush()
    return row


def remove_file(row: OccurrenceFile) -> None:
    row.removed_at = utcnow()


def get_file(db: Session, file_id: int, *, with_data: bool = False) -> OccurrenceFile | None:
    q = select(OccurrenceFile).where(
        OccurrenceFile.id == file_id, OccurrenceFile.removed_at.is_(None)
    )
    if with_data:
        q = q.options(undefer(OccurrenceFile.data))
    return db.scalar(q)


# --- What a run reads -------------------------------------------------------------------


@dataclass(frozen=True)
class Reading:
    """Something from the occurrence for a skill to read: a file the board added (this
    time or last time), or what the board did with Hunter's packet last time."""

    kind: str  # "board file" | "last time"
    title: str
    when: date
    text: str


def _file_text(db: Session, row: OccurrenceFile) -> str:
    return db.scalar(select(OccurrenceFile.text).where(OccurrenceFile.id == row.id)) or ""


def _packet_text(item: HeadStartItem) -> str:
    """What the board kept of one item: the words it sent, its questions and notes, the
    lines of a draft it didn't set aside. Nothing set aside, nothing never sent."""
    if item.status == "set_aside":
        return ""
    if item.kind == "email":
        if item.status != "sent":
            return ""
        return f"Email the board sent ({item.subject}):\n{item.body}"
    if item.kind == "file":
        lines = (item.data or {}).get("lines") or []
        rows = [
            f"{line.get('section', '')} / {line.get('name', '')}: proposed "
            f"{line.get('proposed', 0)} ({line.get('basis', '')})"
            for line in lines
            if isinstance(line, dict)
        ]
        return f"Hunter's draft, {item.title}:\n" + "\n".join(rows) if rows else ""
    if item.kind in ("question", "note"):
        return f"{item.title}: {item.body}"
    return ""


def _reads_board_files(head_start: HeadStart) -> bool:
    """Only a run whose emails reach the board alone reads the board's files: reads
    follow the audience."""
    return automations.audience(head_start.automation) == "board"


def readings(db: Session, head_start: HeadStart) -> list[Reading]:
    """What a run reads from its occurrence, newest occurrence first, within a share of
    HELPER_MAX_CHARS: the board's files on this occurrence and, when its skill builds on
    last year, the previous occurrence's files and what the board kept of its packets.
    Nothing for a run that reaches anyone but the board."""
    if not _reads_board_files(head_start) or head_start.duty is None:
        return []
    occ = of(head_start.duty, head_start.due)
    out = [
        Reading("board file", f.filename, f.created_at.date(), _file_text(db, f))
        for f in files(db, occ.job, occ.deadline)
    ]
    skill = skills.get(head_start.recipe)
    last = previous(occ.job, occ.deadline) if skill and skill.reads_last else None
    if last is not None:
        out += [
            Reading(
                "board file", f"{f.filename} (last time)", f.created_at.date(), _file_text(db, f)
            )
            for f in files(db, occ.job, last)
        ]
        for d in duties_of(occ.job, last):
            for run in runs(db, d, date_of(d, last)):
                if run.status != "ready":
                    continue
                text = "\n\n".join(t for t in map(_packet_text, run.items) if t)
                if text:
                    out.append(Reading("last time", f"{d.title}, due {date_of(d, last)}",
                                       date_of(d, last), text))  # fmt: skip
    cap = get_settings().helper_max_chars // 4
    kept, size = [], 0
    for r in out:
        if not r.text.strip():
            continue
        text = r.text[: max(cap - size, 0)]
        if not text:
            break
        kept.append(Reading(r.kind, r.title, r.when, text))
        size += len(text)
    return kept
