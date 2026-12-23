"""Use cases for the reports automations keep: see a report's findings and decide them.

Only a report's owner and editors see its draft (app/services/reports.py). A decision
(make a finding a todo or a duty, reject it with a reason, change its wording, raise an
explained one anyway, undo) is the same call from the report page, the MCP tools and
anything else, and each one is in the audit log.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from app.audit import audit
from app.models import Duty, Finding, Report
from app.permissions import Perm
from app.services import duties as duty_service
from app.services import findings as finding_service
from app.services import reports as report_service
from app.services.duties import local_today
from app.usecases.base import Actor, Done, NotAllowed, NotFound, UseCaseError

TODO, DUTY, REJECT, EDIT, STILL_RAISE, UNDO = (
    "todo",
    "duty",
    "reject",
    "edit",
    "still_raise",
    "undo",
)
RETIRE = "retire"
ACTIONS = (TODO, DUTY, REJECT, EDIT, STILL_RAISE, UNDO, RETIRE)
REASONS = tuple(finding_service.REASONS)
SECTIONS = (
    ("now", "Needs you"),
    ("ask", "For management"),
    ("info", "FYI"),
)
STATE_WORDS = {
    finding_service.OPEN: "Open",
    finding_service.EXPLAINED: "Explained",
    finding_service.TODO: "Made a todo",
    finding_service.DUTY: "Made a duty",
    finding_service.REJECTED: "Rejected",
    finding_service.RESOLVED: "Resolved",
}


@dataclass(frozen=True)
class TodoDraft:
    """What "Make it a todo" starts from: the finding's own words and its likely owner."""

    title: str
    details: str
    owner: str
    due: date


@dataclass(frozen=True)
class FindingView:
    id: int
    level: str  # now | ask | info
    title: str  # as it reads, with any edit
    detail: str
    original_title: str  # code's own words
    edited: bool
    state: str
    state_words: str
    explanation: str  # what explains it and where, or ""
    explained_by: str  # the source of that explanation
    reason: str  # why it was rejected, in words
    note: str
    duty_id: int | None
    duty_title: str
    duty_due: date | None
    duty_owner: str
    history: str  # what became of it last time
    decided_by: str
    decided_on: date | None
    held: bool  # a rejection from an earlier report keeps it quiet
    hold_until: date | None
    choices: tuple[str, ...]  # what the person may do now
    todo: TodoDraft


@dataclass(frozen=True)
class ReportSummary:
    id: int
    title: str
    made_on: date
    owner: str  # in words
    open: int
    decided: int


@dataclass(frozen=True)
class ReportView:
    id: int
    title: str
    made_on: date
    owner: str  # the group, as stored ("office:treasurer")
    owner_name: str
    editors: tuple[tuple[str, str], ...]  # (group, name)
    editor_choices: tuple[tuple[str, str], ...]
    may_set_editors: bool
    sections: tuple[tuple[str, tuple[FindingView, ...]], ...]  # (heading, findings)
    settled: tuple[FindingView, ...]  # held quiet by an earlier rejection
    owner_choices: tuple[tuple[str, str], ...]  # whom a todo can be for
    repeats: tuple[tuple[str, str], ...]
    reasons: tuple[tuple[str, str], ...]


def _actor_may_open(actor: Actor) -> None:
    actor.require(Perm.REPORTS)


def _report(db: Session, actor: Actor, report_id: int) -> Report:
    _actor_may_open(actor)
    report = db.get(Report, report_id)
    if report is None or not report_service.may_edit(actor.user, report):
        raise NotFound("That report isn't one you can open.")
    return report


def _finding(db: Session, actor: Actor, finding_id: int) -> Finding:
    _actor_may_open(actor)
    f = db.get(Finding, finding_id)
    if f is None or not report_service.may_edit(actor.user, f.report):
        raise NotFound("That finding isn't one you can open.")
    return f


def _choices(f: Finding) -> tuple[str, ...]:
    if f.state == finding_service.OPEN:
        return (TODO, DUTY, REJECT, EDIT)
    if f.state == finding_service.EXPLAINED:
        return (STILL_RAISE, TODO, DUTY, REJECT, EDIT)
    if f.state == finding_service.RESOLVED:
        return ()
    if f.state == finding_service.REJECTED:
        return (EDIT, UNDO, RETIRE)
    return (EDIT, UNDO)


def _view(db: Session, f: Finding, today: date, names: dict[str, str]) -> FindingView:
    e = f.explanation or {}
    duty = db.get(Duty, f.duty_id) if f.duty_id else None
    draft = finding_service.default_todo(f, today)
    who = f.decided_by
    return FindingView(
        id=f.id,
        level=f.level,
        title=finding_service.shown_title(f),
        detail=finding_service.shown_detail(f),
        original_title=f.title,
        edited=bool(f.edited_title),
        state=f.state,
        state_words=STATE_WORDS.get(f.state, f.state),
        explanation=e.get("reason", "") if e.get("status") in ("explained", "partly") else "",
        explained_by=e.get("source", "") if e.get("status") in ("explained", "partly") else "",
        reason=finding_service.REASONS.get(f.reject_reason, ""),
        note=f.note,
        duty_id=duty.id if duty else None,
        duty_title=duty.title if duty else "",
        duty_due=duty.first_due if duty else None,
        duty_owner=", ".join(duty_service.owner_label(o, names) for o in (duty.owners or []))
        if duty
        else "",
        history=f.history,
        decided_by=(who.full_name or who.email) if who else "",
        decided_on=f.decided_at.date() if f.decided_at else None,
        held=f.held,
        hold_until=f.hold_until,
        choices=_choices(f),
        todo=TodoDraft(draft.title, draft.details, draft.owner, draft.due),
    )


def list_reports(db: Session, actor: Actor) -> list[ReportSummary]:
    """The reports this person may open, newest first."""
    _actor_may_open(actor)
    out = []
    for r in report_service.visible_to(db, actor.user):
        open_ = sum(f.state in finding_service.UNDECIDED for f in r.findings)
        decided = sum(
            f.state not in (*finding_service.UNDECIDED, finding_service.RESOLVED)
            for f in r.findings
        )
        out.append(
            ReportSummary(
                id=r.id,
                title=r.title,
                made_on=r.created_at.date(),
                owner=report_service.group_name(db, r.owner),
                open=open_,
                decided=decided,
            )  # fmt: skip
        )
    return out


def get_report(db: Session, actor: Actor, report_id: int) -> ReportView:
    report = _report(db, actor, report_id)
    today = local_today()
    choices = duty_service.assignee_choices(db)
    names = choices.names()
    live = [f for f in report.findings if f.state != finding_service.RESOLVED]
    views = [_view(db, f, today, names) for f in live]
    sections = tuple(
        (heading, tuple(v for v in views if v.level == level and not v.held))
        for level, heading in SECTIONS
    )
    owners = [*choices.groups, *choices.offices, *choices.board, *choices.management]
    return ReportView(
        id=report.id,
        title=report.title,
        made_on=report.created_at.date(),
        owner=report.owner,
        owner_name=report_service.group_name(db, report.owner),
        editors=tuple((g, report_service.group_name(db, g)) for g in report.editors or []),
        editor_choices=tuple(report_service.editor_choices(db, report)),
        may_set_editors=report_service.is_owner(actor.user, report),
        sections=tuple(s for s in sections if s[1]),
        settled=tuple(v for v in views if v.held),
        owner_choices=tuple(owners),
        repeats=tuple((r, duty_service.repeat_label(r)) for r in duty_service.REPEATS),
        reasons=tuple(finding_service.REASONS.items()),
    )


def latest_report(db: Session, actor: Actor) -> int:
    """The id of the newest report this person may open."""
    rows = list_reports(db, actor)
    if not rows:
        raise NotFound("There's no report for you to work through yet.")
    return rows[0].id


def decide(
    db: Session,
    actor: Actor,
    finding_id: int,
    action: str,
    *,
    title: str = "",
    details: str = "",
    owner: str = "",
    due: date | None = None,
    repeat: str = "",
    reason: str = "",
    note: str = "",
    until: date | None = None,
) -> Done:
    """Do `action` to the finding: todo, duty, reject, edit, still_raise, undo or retire
    (stop using a rejection's note and end its hold)."""
    f = _finding(db, actor, finding_id)
    if action not in _choices(f):
        raise UseCaseError(
            "That can't be done to this finding now."
            if action in ACTIONS
            else "Pick todo, duty, reject, edit, still_raise, undo or retire.",
            code="bad_choice",
        )
    by = actor.user
    try:
        if action in (TODO, DUTY):
            draft = finding_service.default_todo(f, local_today())
            fields = finding_service.TodoFields(
                title=title or draft.title,
                details=details if (title or details) else draft.details,
                owner=owner or draft.owner,
                due=due or draft.due,
                repeat="none" if action == TODO else (repeat or "monthly"),
            )
            if fields.repeat == "none" and action == DUTY:
                raise finding_service.FindingError("A duty repeats: pick how often.")
            duty = finding_service.make_duty(db, f, by, fields)
            message = f'Added "{duty.title}" to the duty calendar.'
        elif action == REJECT:
            finding_service.reject(db, f, by, reason, note, until)
            message = (
                f"Rejected. It stays quiet until {f.hold_until:%B %-d, %Y} unless it gets worse."
            )
        elif action == EDIT:
            finding_service.edit(f, title, details)
            message = "Saved the new wording."
        elif action == STILL_RAISE:
            finding_service.still_raise(f, by)
            message = "It's raised again."
        elif action == RETIRE:
            finding_service.retire(db, f)
            message = "Retired. The review stops reading its note and raises it next time."
        else:
            finding_service.undo(db, f, by)
            message = "Undone."
    except finding_service.FindingError as exc:
        raise UseCaseError(str(exc)) from None
    audit(
        db, f"finding.{action}", actor=by, target_type="finding", target_id=f.id, ip=actor.ip,
        report_id=f.report_id, key=f.key, reason=reason if action == REJECT else "",
    )  # fmt: skip
    db.commit()
    return Done(message, f.id)


def set_editors(db: Session, actor: Actor, report_id: int, groups: list[str]) -> Done:
    """Who besides its owner may see and edit the report: the owner decides."""
    report = _report(db, actor, report_id)
    if not report_service.is_owner(actor.user, report):
        raise NotAllowed("Only the report's owner can change who edits it.")
    try:
        report_service.set_editors(db, report, groups)
    except report_service.ReportError as exc:
        raise UseCaseError(str(exc)) from None
    audit(
        db, "report.editors", actor=actor.user, target_type="report", target_id=report.id,
        ip=actor.ip, editors=list(report.editors),
    )  # fmt: skip
    db.commit()
    return Done("Saved who can edit it.", report.id)


@dataclass(frozen=True)
class BoardNote:
    """What an editor told an automation about a finding: a note in force, or a report
    that the numbers were wrong."""

    finding_id: int
    report_id: int
    report_title: str
    title: str
    reason: str
    note: str
    said_on: date | None
    until: date | None


@dataclass(frozen=True)
class NotesView:
    automation: str
    notes: tuple[BoardNote, ...]  # "already explained", read by the explanation step
    wrong: tuple[BoardNote, ...]  # "the numbers are wrong": for whoever fixes the code
    limit: int


def _note(f: Finding) -> BoardNote:
    return BoardNote(
        finding_id=f.id, report_id=f.report_id, report_title=f.report.title if f.report else "",
        title=finding_service.shown_title(f),
        reason=finding_service.REASONS.get(f.reject_reason, ""),
        note=f.note, said_on=f.rejected_on, until=f.hold_until,
    )  # fmt: skip


def board_notes(db: Session, actor: Actor) -> list[NotesView]:
    """For each automation whose reports this person edits: the notes in force, and what
    was reported wrong."""
    _actor_may_open(actor)
    seen: dict[int, NotesView] = {}
    for r in report_service.visible_to(db, actor.user):
        if r.automation_id is None or r.automation_id in seen:
            continue
        seen[r.automation_id] = NotesView(
            automation=r.automation.name if r.automation else "",
            notes=tuple(_note(f) for f in finding_service.live_notes(db, r.automation_id)),
            wrong=tuple(_note(f) for f in finding_service.reported_wrong(db, r.automation_id)),
            limit=finding_service.MAX_NOTES,
        )
    return list(seen.values())
