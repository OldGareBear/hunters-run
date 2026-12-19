"""Use cases for the runway on a duty's page: one occurrence of its job (the 2027
budget), step by step in date order, with each step's automations, what Hunter prepared
for it (its packets), the files the board added, and a one-tap Mark done.

Board members only (Perm.HEAD_STARTS), like the packets themselves. Filing a file among
the documents also needs Perm.DOCS_UPLOAD and a folder the person may add to. The rules
are in app/services/occurrences.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import utcnow
from app.models import Duty, OccurrenceFile
from app.permissions import Perm, has_perm
from app.services import doc_adding, occurrences
from app.services import duties as duty_service
from app.services import duty_automations as automations
from app.services.helpers import skills
from app.usecases.base import Actor, Done, NotFound, Person, UseCaseError
from app.usecases.head_starts import HeadStartView

MAX_NOTE = duty_service.MAX_NOTE


# --- What callers get back ---------------------------------------------------------------


@dataclass(frozen=True)
class FileView:
    id: int
    filename: str
    size: int
    added_by: Person | None
    added_at: datetime
    added_on: str  # the step it was added on
    filed_path: str
    filed_at: datetime | None


@dataclass(frozen=True)
class PlanView:
    """One automation of a step, and where it stands for this occurrence."""

    automation_id: int
    name: str
    sentence: str
    kind: str  # see occurrences.Plan
    day: date | None
    step: str
    run_id: int | None


@dataclass(frozen=True)
class StepView:
    duty_id: int
    title: str
    due: date
    is_job: bool
    here: bool  # the page this is shown on
    done_by: Person | None
    done_by_email: str
    done_at: datetime | None
    done_note: str
    overdue: bool
    can_mark: bool
    plans: tuple[PlanView, ...]
    runs: tuple[HeadStartView, ...]
    files: tuple[FileView, ...]

    @property
    def done(self) -> bool:
        return self.done_at is not None


@dataclass(frozen=True)
class Folder:
    value: str
    label: str
    depth: int


@dataclass(frozen=True)
class RunwayView:
    job_id: int
    job_title: str
    deadline: date
    current: date | None  # the occurrence the page opens on
    earlier: tuple[date, ...]
    steps: tuple[StepView, ...]
    folders: tuple[Folder, ...]  # where a file can be filed among the documents
    max_mb: int
    today: date

    @property
    def is_current(self) -> bool:
        return self.deadline == self.current


def _duty(db: Session, duty_id: int) -> Duty:
    duty = db.scalar(select(Duty).where(Duty.id == duty_id))
    if duty is None:
        raise NotFound("That duty isn't on the calendar any more.")
    return duty


def _file(db: Session, file_id: int, *, with_data: bool = False) -> OccurrenceFile:
    row = occurrences.get_file(db, file_id, with_data=with_data)
    if row is None:
        raise NotFound("That file isn't there any more.")
    return row


def _file_view(row: OccurrenceFile, titles: dict[int, str]) -> FileView:
    return FileView(
        id=row.id,
        filename=row.filename,
        size=row.size,
        added_by=Person.of(row.uploaded_by),
        added_at=row.created_at,
        added_on=titles.get(row.duty_id or 0, ""),
        filed_path=row.filed_path,
        filed_at=row.filed_at,
    )


def _folders(db: Session, actor: Actor) -> tuple[Folder, ...]:
    if not has_perm(actor.user, Perm.DOCS_UPLOAD):
        return ()
    try:
        found = doc_adding.targets_for(db, actor.user)
    except Exception:  # a store that can't be listed just offers nowhere to file
        return ()
    return tuple(
        Folder("/".join(t.path), label, depth) for t, depth, label in doc_adding.outline(found)
    )


def runway(
    db: Session, actor: Actor, duty_id: int, deadline: date | None = None
) -> RunwayView | None:
    """The runway of one occurrence of the duty's job: the one given by its deadline, or
    the job's current one. None when the job has no due date to show."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    job = occurrences.job_of(duty)
    today = duty_service.local_today()
    current = occurrences.current(db, job, today)
    if deadline is None or not occurrences.is_deadline(job, deadline):
        deadline = current
    if deadline is None:
        return None
    done = duty_service.marked(db)
    found = occurrences.duties_of(job, deadline)
    titles = {d.id: d.title for d in found}
    by_step: dict[int, list[FileView]] = {}
    for f in occurrences.files(db, job, deadline):
        step_id = f.duty_id if f.duty_id in titles else job.id
        by_step.setdefault(step_id, []).append(_file_view(f, titles))
    steps = []
    for d in found:
        due = occurrences.date_of(d, deadline)
        row = done.get(d.id, {}).get(due)
        plans = []
        for auto in automations.for_duty(db, d.id):
            if skills.get(auto.skill) is None:
                continue
            p = occurrences.plan(db, auto, d, due, today)
            plans.append(
                PlanView(
                    automation_id=auto.id,
                    name=auto.name,
                    sentence=automations.describe(db, auto),
                    kind=p.kind,
                    day=p.day,
                    step=p.step,
                    run_id=p.run.id if p.run is not None else None,
                )
            )
        steps.append(
            StepView(
                duty_id=d.id,
                title=d.title,
                due=due,
                is_job=d.id == job.id,
                here=d.id == duty.id,
                done_by=Person.of(row.completed_by) if row else None,
                done_by_email=row.completed_by_email if row else "",
                done_at=row.completed_at if row else None,
                done_note=row.note if row else "",
                overdue=row is None and due < today,
                can_mark=duty_service.can_mark(d, due, today),
                plans=tuple(plans),
                runs=tuple(HeadStartView.of(h) for h in occurrences.runs(db, d, due)),
                files=tuple(by_step.get(d.id, [])),
            )
        )
    return RunwayView(
        job_id=job.id,
        job_title=job.title,
        deadline=deadline,
        current=current,
        earlier=tuple(occurrences.earlier(db, job, deadline)),
        steps=tuple(steps),
        folders=_folders(db, actor),
        max_mb=occurrences.MAX_MB,
        today=today,
    )


def back(db: Session, duty_id: int, due: date) -> str:
    """Where a button on the runway lands: the job's page, on this occurrence."""
    duty = db.get(Duty, duty_id)
    if duty is None:
        return "/duties"
    occ = occurrences.of(duty, due)
    return f"/duties/{occ.job.id}?due={occ.deadline.isoformat()}#runway"


# --- Marking a step done ----------------------------------------------------------------


def mark_done(db: Session, actor: Actor, duty_id: int, due: date, *, note: str = "") -> Done:
    """Mark one step's date in the occurrence done, from its packet. Starts any
    automation of the job that waits for it, as marking it anywhere else does."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    try:
        duty_service.mark_done(
            db, duty, due, by=actor.user, today=duty_service.local_today(), note=note[:MAX_NOTE]
        )
    except duty_service.DutyError as exc:
        raise UseCaseError(str(exc)) from None
    audit(db, "duty.done", actor=actor.user, target_type="duty", target_id=duty.id,
          ip=actor.ip, due=due.isoformat(), where="runway")  # fmt: skip
    db.commit()
    return Done(f"Marked {duty.title} done for {due:%b} {due.day}.", duty.id)


def mark_not_done(db: Session, actor: Actor, duty_id: int, due: date) -> Done:
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    if duty_service.mark_not_done(db, duty, due):
        audit(db, "duty.not_done", actor=actor.user, target_type="duty", target_id=duty.id,
              ip=actor.ip, due=due.isoformat(), where="runway")  # fmt: skip
        db.commit()
    return Done(f"{duty.title} is open again for {due:%b} {due.day}.", duty.id)


# --- The board's own files ---------------------------------------------------------------


def add_file(
    db: Session, actor: Actor, duty_id: int, due: date, *, filename: str, data: bytes
) -> Done:
    """Add a file to the occurrence that this step's due date belongs to."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    occ = occurrences.of(duty, due)
    if not occurrences.is_deadline(occ.job, occ.deadline):
        raise UseCaseError("That isn't one of this duty's due dates.")
    try:
        row = occurrences.add_file(db, occ, duty, filename, data, by=actor.user)
    except occurrences.FileError as exc:
        raise UseCaseError(str(exc)) from None
    audit(db, "occurrence.file_added", actor=actor.user, target_type="occurrence_file",
          target_id=row.id, ip=actor.ip, job=occ.job.id, deadline=occ.deadline.isoformat(),
          size=row.size)  # fmt: skip
    db.commit()
    read = "" if row.text else " Hunter can't read its words, but it's kept here."
    return Done(f"Added {row.filename}.{read}", row.id)


def remove_file(db: Session, actor: Actor, file_id: int) -> Done:
    actor.require(Perm.HEAD_STARTS)
    row = _file(db, file_id)
    occurrences.remove_file(row)
    audit(db, "occurrence.file_removed", actor=actor.user, target_type="occurrence_file",
          target_id=row.id, ip=actor.ip)  # fmt: skip
    db.commit()
    return Done(f"Removed {row.filename}.", row.id)


def file_back(db: Session, file_id: int) -> str:
    row = db.get(OccurrenceFile, file_id)
    if row is None:
        return "/duties"
    return f"/duties/{row.job_id}?due={row.deadline.isoformat()}#runway"


def download_file(db: Session, actor: Actor, file_id: int) -> tuple[str, str, bytes]:
    """(filename, content type, bytes) of a file the board added."""
    actor.require(Perm.HEAD_STARTS)
    row = _file(db, file_id, with_data=True)
    return row.filename, row.content_type, row.data


def file_away(db: Session, actor: Actor, file_id: int, *, folder: str) -> Done:
    """File a copy among the documents, in a folder of the store the person may add to
    (its year folder, if it's filed by year). The folder decides who sees it there, as
    on the Documents page. The caller has the store read again."""
    actor.require(Perm.HEAD_STARTS)
    actor.require(Perm.DOCS_UPLOAD)
    from app.stores import StoreError

    row = _file(db, file_id, with_data=True)
    targets = doc_adding.targets_for(db, actor.user)
    target = next((t for t in targets if "/".join(t.path) == folder), None)
    if target is None:
        raise UseCaseError("Choose a folder to file it in.")
    try:
        inner, path = doc_adding.destination(
            actor.user, target, row.filename, duty_service.local_today()
        )
        stored = target.store.add_file(path, row.data)
    except (doc_adding.AddError, StoreError) as exc:
        raise UseCaseError(str(exc)) from None
    row.filed_path, row.filed_at = stored.path_display, utcnow()
    audit(db, f"document.added_to_{target.store.kind}", actor=actor.user, ip=actor.ip,
          path=stored.path_display, roles=inner.roles, occurrence_file=row.id)  # fmt: skip
    db.commit()
    return Done(
        f"Filed {row.filename} in {inner.label} in {target.store.name}. It shows on the "
        "Documents page once the portal has read it, usually within a minute.",
        row.id,
    )
