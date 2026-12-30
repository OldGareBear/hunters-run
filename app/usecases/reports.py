"""Use cases for the reports automations keep: work a report through and publish it.

Only a report's owner and editors see its draft (app/services/reports.py). Working it
through is the same calls from the report page, the MCP tools and anything else, each in
the audit log: decide a finding (make it a todo, add context, take it out with a reason,
change its wording, undo), or say what should change and have the report rewritten
(app/services/report_turns.py), then undo the newest step or say whether later reports
learn from it.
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
from app.services import report_publishing as publishing
from app.services import report_turns as turn_service
from app.services import report_writing
from app.services import reports as report_service
from app.services.duties import local_today
from app.usecases.base import Actor, Done, NotAllowed, NotFound, UseCaseError, plain

TODO, DUTY, CONTEXT, REJECT, EDIT, UNDO, RETIRE = (
    "todo",
    "duty",
    "context",
    "reject",
    "edit",
    "undo",
    "retire",
)
ACTIONS = (TODO, DUTY, CONTEXT, REJECT, EDIT, UNDO, RETIRE)
REASONS = tuple(finding_service.REASONS)
LEVEL_ORDER = {"now": 0, "ask": 1, "info": 2}
STATE_WORDS = {
    finding_service.OPEN: "To decide",
    finding_service.EXPLAINED: "To decide",
    finding_service.TODO: "Todo",
    finding_service.DUTY: "Repeating todo",
    finding_service.REJECTED: "Taken out",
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
    context: str  # what an editor added
    remember: bool  # whether later reports learn from what was said about it
    undecided: bool
    status: str  # what's been decided, in a line ("Todo for the Treasurer, due Jan 6")


@dataclass(frozen=True)
class TurnView:
    id: int
    kind: str  # say | todo | context | reject | edit
    said: str  # the editor's words ("" for a button)
    reply: str
    by: str
    on: date
    undone: bool
    ask_remember: bool  # still to say whether later reports learn from it
    remember: bool | None
    newest: bool  # the one Undo undoes


@dataclass(frozen=True)
class ReportSummary:
    id: int
    title: str
    made_on: date
    owner: str  # in words
    open: int
    decided: int
    may_edit: bool  # else: only a published version to read
    versions: int


@dataclass(frozen=True)
class VersionView:
    number: int
    published_on: date
    published_by: str
    changes: tuple[str, ...]
    shared_with: tuple[str, ...]  # the groups it was emailed to, in words


@dataclass(frozen=True)
class PublishedView:
    """The newest published version, as someone who reads it (not an editor) sees it."""

    id: int
    title: str
    number: int
    published_on: date
    text: str
    tables: tuple[dict, ...]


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
    findings: tuple[FindingView, ...]  # undecided first, then decided
    decided: int
    total: int
    turns: tuple[TurnView, ...]
    blocks: tuple[tuple[str, bool], ...]  # the write-up's paragraphs, and whether just changed
    behind: bool  # the findings changed since the write-up was written
    settled: tuple[FindingView, ...]  # held quiet by an earlier rejection
    owner_choices: tuple[tuple[str, str], ...]  # whom a todo can be for
    repeats: tuple[tuple[str, str], ...]
    reasons: tuple[tuple[str, str], ...]
    status: str  # draft | published
    draft: str
    draft_edited: bool
    owner_note: str
    visibility: str
    visibility_choices: tuple[tuple[str, str], ...]
    share_choices: tuple[tuple[str, str], ...]
    versions: tuple[VersionView, ...]
    unpublished_changes: bool  # the draft differs from the newest version
    # The board's notes on findings a run of the same month stopped raising after the
    # checks changed, that no new finding took over: (title, what the board said).
    left_behind: tuple[tuple[str, str], ...] = ()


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
    if f.state in finding_service.UNDECIDED:
        return (TODO, DUTY, CONTEXT, REJECT, EDIT)
    if f.state == finding_service.RESOLVED:
        return ()
    if f.state == finding_service.REJECTED:
        return (CONTEXT, EDIT, UNDO, RETIRE)
    return (CONTEXT, EDIT, UNDO)


def _status(f: Finding, duty: Duty | None, owner: str) -> str:
    if f.state in (finding_service.TODO, finding_service.DUTY) and duty is not None:
        when = (
            duty_service.repeat_label(duty.repeat).lower()
            if duty.repeat != "none"
            else f"due {duty.first_due:%B %-d}"
        )
        return f"Todo for {owner}, {when}" if owner else f"Todo, {when}"
    if f.state == finding_service.REJECTED:
        why = finding_service.REASONS.get(f.reject_reason, "Taken out")
        return f"Taken out: {why.lower()}" + (f". {f.note}" if f.note else "")
    return ""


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
        context=f.context,
        remember=f.remember,
        undecided=f.state in finding_service.UNDECIDED,
        status=_status(
            f,
            duty,
            ", ".join(duty_service.owner_label(o, names) for o in (duty.owners or []))
            if duty
            else "",
        ),
    )


def _turn(t, newest_id: int | None) -> TurnView:
    who = t.by
    return TurnView(
        id=t.id, kind=t.kind, said=t.text, reply=t.reply,
        by=(who.full_name or who.email) if who else "", on=t.created_at.date(), undone=t.undone,
        ask_remember=t.kind == turn_service.SAY and t.remember is None and not t.undone,
        remember=t.remember, newest=t.id == newest_id,
    )  # fmt: skip


def list_reports(db: Session, actor: Actor) -> list[ReportSummary]:
    """The reports this person may open, newest first."""
    _actor_may_open(actor)
    out = []
    for r in report_service.readable_by(db, actor.user):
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
                may_edit=report_service.may_edit(actor.user, r),
                versions=len(r.versions),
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
    shown = sorted(
        (v for v in views if not v.held),
        key=lambda v: (not v.undecided, LEVEL_ORDER.get(v.level, 3)),
    )
    newest = turn_service.newest_live(report)
    changed = turn_service.changed_blocks(report)
    text = publishing.draft_text(db, report)
    blocks = tuple((b.strip(), b.strip() in changed) for b in text.split("\n\n") if b.strip())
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
        findings=tuple(shown),
        decided=sum(not v.undecided for v in shown),
        total=len(shown),
        turns=tuple(_turn(t, newest.id if newest else None) for t in report.turns),
        blocks=blocks,
        behind=report_writing.is_behind(db, report),
        settled=tuple(v for v in views if v.held),
        left_behind=tuple(
            (finding_service.shown_title(f), f.context or f.note or "Decided earlier.")
            for f in finding_service.stranded(report)
        ),
        owner_choices=tuple(owners),
        repeats=tuple((r, duty_service.repeat_label(r)) for r in duty_service.REPEATS),
        reasons=tuple(finding_service.REASONS.items()),
        status=report.status,
        draft=publishing.draft_text(db, report),
        draft_edited=report.draft_edited,
        owner_note=report.owner_note,
        visibility=report.visibility,
        visibility_choices=tuple(publishing.visibility_choices(report)),
        share_choices=tuple(publishing.share_choices(db, report)),
        versions=tuple(_version(db, v) for v in reversed(report.versions)),
        unpublished_changes=_unpublished(db, report),
    )


def _unpublished(db: Session, report: Report) -> bool:
    if not report.versions:
        return True
    last = report.versions[-1]
    return last.text != publishing.draft_text(db, report).strip()


def _version(db: Session, v) -> VersionView:
    who = v.published_by
    return VersionView(
        number=v.number,
        published_on=v.published_at.date(),
        published_by=(who.full_name or who.email) if who else "",
        changes=tuple(v.changes or []),
        shared_with=tuple(report_service.group_name(db, s["group"]) for s in v.shared or []),
    )


def get_published(db: Session, actor: Actor, report_id: int) -> PublishedView:
    """The newest published version, for someone allowed to read it."""
    _actor_may_open(actor)
    report = db.get(Report, report_id)
    if report is None or not report.versions or not publishing.may_view(actor.user, report):
        raise NotFound("That report isn't one you can open.")
    v = report.versions[-1]
    return PublishedView(
        id=report.id, title=report.title, number=v.number, published_on=v.published_at.date(),
        text=v.text, tables=tuple(plain(v.tables or [])),
    )  # fmt: skip


@dataclass(frozen=True)
class PrintView:
    """A published version laid out for paper or a PDF."""

    id: int
    title: str
    number: int
    published_on: date
    blocks: tuple[publishing.Block, ...]
    tables: tuple[dict, ...]
    community: str


def get_printable(
    db: Session, actor: Actor, report_id: int, number: int | None = None
) -> PrintView:
    """A published version to print: the newest for anyone who may read it, or an
    earlier one by its number for the report's owner and editors."""
    from app.config import get_settings

    _actor_may_open(actor)
    report = db.get(Report, report_id)
    if report is None or not report.versions or not publishing.may_view(actor.user, report):
        raise NotFound("That report has no published version you can open.")
    v = report.versions[-1]
    if number is not None and number != v.number:
        if not report_service.may_edit(actor.user, report):
            raise NotFound("That version isn't one you can open.")
        v = next((x for x in report.versions if x.number == number), None)
        if v is None:
            raise NotFound("That report has no such version.")
    return PrintView(
        id=report.id, title=report.title, number=v.number, published_on=v.published_at.date(),
        blocks=tuple(publishing.blocks(v.text)), tables=tuple(plain(v.tables or [])),
        community=get_settings().hoa_name,
    )  # fmt: skip


def current_id(db: Session, report_id: int) -> int:
    """The report to show for this id: the one that replaced it, if one did."""
    report = db.get(Report, report_id)
    return report_service.current(db, report).id if report is not None else report_id


def may_edit(db: Session, actor: Actor, report_id: int) -> bool:
    report = db.get(Report, report_id)
    return report is not None and report_service.may_edit(actor.user, report)


def _owned(db: Session, actor: Actor, report_id: int) -> Report:
    report = _report(db, actor, report_id)
    if not report_service.is_owner(actor.user, report):
        raise NotAllowed("Only the report's owner can do that.")
    return report


def _publishing(call) -> None:
    try:
        call()
    except publishing.PublishError as exc:
        raise UseCaseError(str(exc)) from None


def update_draft(
    db: Session,
    actor: Actor,
    report_id: int,
    *,
    refresh: bool = False,
    force: bool = False,
    text: str | None = None,
    owner_note: str | None = None,
) -> Done:
    """Refresh the draft from the findings, or change its words or the owner's note.
    Editors may change the words; only the owner writes the owner's note."""
    report = _report(db, actor, report_id)
    if owner_note is not None and not report_service.is_owner(actor.user, report):
        raise NotAllowed("Only the report's owner writes its note.")
    _publishing(lambda: publishing.save_draft(report, text, owner_note))
    if refresh:
        _publishing(lambda: publishing.refresh_draft(db, report, force=force))
    audit(
        db, "report.draft", actor=actor.user, target_type="report", target_id=report.id,
        ip=actor.ip, refreshed=refresh, edited=text is not None,
    )  # fmt: skip
    db.commit()
    return Done("Refreshed the draft." if refresh else "Saved the draft.", report.id)


def publish(db: Session, actor: Actor, report_id: int) -> Done:
    """Publish the draft as the next version. Sends nothing."""
    report = _owned(db, actor, report_id)
    version = None

    def call():
        nonlocal version
        version = publishing.publish(db, report, actor.user)

    _publishing(call)
    audit(
        db, "report.published", actor=actor.user, target_type="report", target_id=report.id,
        ip=actor.ip, version=version.number,
    )  # fmt: skip
    db.commit()
    who = dict(publishing.VISIBILITY)[report.visibility].lower()
    return Done(
        f"Published version {version.number}. Nothing was sent; {who} can read it.", report.id
    )


def set_visibility(db: Session, actor: Actor, report_id: int, visibility: str) -> Done:
    report = _owned(db, actor, report_id)
    _publishing(lambda: publishing.set_visibility(report, visibility))
    audit(
        db, "report.visibility", actor=actor.user, target_type="report", target_id=report.id,
        ip=actor.ip, visibility=visibility,
    )  # fmt: skip
    db.commit()
    return Done(f"{publishing.VISIBILITY[visibility]} can read it now.", report.id)


def share(db: Session, actor: Actor, report_id: int, group: str) -> Done:
    """Email the newest version to a group on the portal."""
    report = _owned(db, actor, report_id)
    sent = 0

    def call():
        nonlocal sent
        sent = publishing.share(db, report, actor.user, group)

    _publishing(call)
    audit(
        db, "report.shared", actor=actor.user, target_type="report", target_id=report.id,
        ip=actor.ip, group=group, version=report.versions[-1].number, recipients=sent,
    )  # fmt: skip
    db.commit()
    name = report_service.group_name(db, group)
    return Done(f"Emailed version {report.versions[-1].number} to {name} ({sent}).", report.id)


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
    context: str = "",
    remember: bool = True,
) -> Done:
    """Do `action` to the finding: todo (with `repeat` for one that repeats; duty is the
    same with a monthly default), context (add or change what it should say), reject
    (take it out, with a reason), edit (its wording), undo, or retire (stop later runs
    reading a rejection's note). `remember` says whether later reports learn from a
    rejection or context."""
    f = _finding(db, actor, finding_id)
    if action not in _choices(f):
        raise UseCaseError(
            "That can't be done to this finding now."
            if action in ACTIONS
            else "Pick todo, context, reject, edit, undo or retire.",
            code="bad_choice",
        )
    by, report = actor.user, f.report
    try:
        if action in (TODO, DUTY):
            draft = finding_service.default_todo(f, local_today())
            how = repeat or ("monthly" if action == DUTY else "none")
            fields = finding_service.TodoFields(
                title=title or draft.title,
                details=details if (title or details) else draft.details,
                owner=owner or draft.owner,
                due=due or draft.due,
                repeat=how,
            )
            duty = finding_service.make_duty(db, f, by, fields)
            message = f'Added the todo "{duty.title}".'
            turn_service.record(
                report, by, turn_service.TODO, f, message,
                effects=[{"finding": f.id, "do": "decision"}],
            )  # fmt: skip
        elif action == CONTEXT:
            was, was_remember = f.context, f.remember
            finding_service.add_context(db, f, context, remember=remember)
            message = "Saved the context." if f.context else "Took the context off."
            turn_service.record(
                report, by, turn_service.CONTEXT, f, message, text=f.context, remember=remember,
                effects=[{"finding": f.id, "do": "context", "was": was, "remember": was_remember}],
            )  # fmt: skip
        elif action == REJECT:
            finding_service.reject(db, f, by, reason, note, until, remember=remember)
            message = (
                f"Taken out. It stays quiet until {f.hold_until:%B %-d, %Y} unless it gets worse."
                if remember
                else "Taken out of this report. Next month's review can raise it again."
            )
            turn_service.record(
                report, by, turn_service.REJECT, f, message, text=f.note, remember=remember,
                effects=[{"finding": f.id, "do": "decision"}],
            )  # fmt: skip
        elif action == EDIT:
            was = {"title": f.edited_title, "detail": f.edited_detail}
            finding_service.edit(f, title, details)
            message = "Saved the new wording."
            turn_service.record(
                report, by, turn_service.EDIT, f, message,
                effects=[{"finding": f.id, "do": "edit", **was}],
            )  # fmt: skip
        elif action == RETIRE:
            finding_service.retire(db, f)
            message = "Retired. The review stops reading its note and raises it next time."
        else:
            finding_service.undo(db, f, by)
            turn_service.forget_decision(report, f.id)
            message = "Undone."
    except finding_service.FindingError as exc:
        raise UseCaseError(str(exc)) from None
    audit(
        db, f"finding.{action}", actor=by, target_type="finding", target_id=f.id, ip=actor.ip,
        report_id=f.report_id, key=f.key, reason=reason if action == REJECT else "",
    )  # fmt: skip
    db.commit()
    return Done(message, f.id)


def _turns(call) -> None:
    try:
        call()
    except turn_service.TurnError as exc:
        raise UseCaseError(str(exc)) from None


def say(db: Session, actor: Actor, report_id: int, text: str, *, model=None) -> Done:
    """Tell the report what should change: it's rewritten to answer, and a finding the
    words settle or explain is changed to match. The answer is the reply, in a line."""
    report = _report(db, actor, report_id)
    turn = None

    def call():
        nonlocal turn
        turn = turn_service.say(db, report, actor.user, text, model=model)

    _turns(call)
    audit(
        db, "report.said", actor=actor.user, target_type="report", target_id=report.id,
        ip=actor.ip, turn=turn.id, changed=len(turn.effects or []),
    )  # fmt: skip
    db.commit()
    return Done(turn.reply, report.id)


def undo_turn(db: Session, actor: Actor, report_id: int) -> Done:
    """Undo the newest step taken on the report, said or done."""
    report = _report(db, actor, report_id)
    turn = None

    def call():
        nonlocal turn
        turn = turn_service.undo(db, report, actor.user)

    _turns(call)
    audit(
        db, "report.undone", actor=actor.user, target_type="report", target_id=report.id,
        ip=actor.ip, turn=turn.id,
    )  # fmt: skip
    db.commit()
    return Done(
        "Undone." if turn.kind != turn_service.SAY else "Undone. The report is back as it was.",
        report.id,
    )


def remember_turn(db: Session, actor: Actor, report_id: int, turn_id: int, value: bool) -> Done:
    """Whether later reports learn from what was said in a turn."""
    report = _report(db, actor, report_id)
    turn = next((t for t in report.turns if t.id == turn_id), None)
    if turn is None:
        raise NotFound("That step isn't on this report.")
    _turns(lambda: turn_service.set_remember(db, report, turn, value))
    db.commit()
    return Done("Next month's review will know." if value else "Kept to this report.", report.id)


def rewrite(db: Session, actor: Actor, report_id: int, *, model=None) -> Done:
    """Write the report up again from the findings as they stand."""
    report = _report(db, actor, report_id)
    try:
        if not report_writing.write_up(db, report, model=model):
            report_writing.keep(db, report, publishing.build_draft(db, report))
    except report_writing.WritingError as exc:
        raise UseCaseError(str(exc)) from None
    db.commit()
    return Done("Rewrote the report.", report.id)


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
