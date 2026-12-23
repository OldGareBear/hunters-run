"""Working a report through as a conversation, for any report an automation keeps.

Each step is a turn (models.ReportTurn): something an editor said, or did to a finding
with a button. What was said goes to the model with everything said before, on top of
what the report was written from, and the report comes back rewritten
(report_writing.write). When the latest words say a finding is explained or wrong, or
give a fact about one, that's applied to the finding too, so the buttons and the talk
keep one history.

- Undo: the newest turn that isn't undone, whatever its kind. What it changed comes
  back as it was, and for a turn that rewrote the report, the words before it.
- Remembering: after a turn that said something, the editor says whether later reports
  learn from it ("Remember for next month") or not ("Just this report"). A finding it
  touched keeps or drops its note and context for later runs (findings.keep_to_this_report);
  a remembered turn about no one finding becomes how the owner likes the report written.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import Finding, Report, ReportTurn, User
from app.services import duties as duty_service
from app.services import findings as finding_service
from app.services import report_publishing, report_writing

SAY, TODO, CONTEXT, REJECT, EDIT = "say", "todo", "context", "reject", "edit"
KINDS = (SAY, TODO, CONTEXT, REJECT, EDIT)
MAX_SAID = 1_000


class TurnError(ValueError):
    """Shown to the person as it is."""


def history(report: Report) -> list[ReportTurn]:
    return list(report.turns)


def newest_live(report: Report) -> ReportTurn | None:
    live = [t for t in report.turns if not t.undone]
    return live[-1] if live else None


def record(
    report: Report,
    by: User | None,
    kind: str,
    finding: Finding | None,
    reply: str,
    *,
    text: str = "",
    effects: list[dict] | None = None,
    remember: bool | None = None,
) -> ReportTurn:
    """A step taken with a button, kept in the history (it rewrites nothing)."""
    turn = ReportTurn(
        kind=kind, text=text, reply=reply,
        finding_id=finding.id if finding else None, effects=effects or [], before="",
        remember=remember, by_id=by.id if by else None,
    )  # fmt: skip
    report.turns.append(turn)
    return turn


def say(db: Session, report: Report, by: User | None, text: str, *, model=None) -> ReportTurn:
    """An editor's words: the report rewritten to answer them, and any finding they
    settle or explain changed to match."""
    from app.config import get_settings
    from app.services.helpers import runs

    try:
        text = finding_service.board_words(db, text, MAX_SAID, "what you say")
    except finding_service.FindingError as exc:
        raise TurnError(str(exc)) from None
    if not text:
        raise TurnError("Say what should change.")
    model = model if model is not None else runs.get_model(report_writing.WEB_TIMEOUT)
    name = get_settings().helper_model
    try:
        written, reply = report_writing.write(db, report, model, name, new=text)
    except report_writing.WritingError as exc:
        raise TurnError(str(exc)) from None
    runs.record_usage(db, reply, name)
    before = report.draft or report_publishing.build_draft(db, report)
    effects: list[dict] = []
    for f, why in written.take_out:
        if f.state in finding_service.UNDECIDED:
            finding_service.reject(db, f, by, "explained", why)
            effects.append({"finding": f.id, "do": "decision"})
    for f, words in written.context:
        was, was_remember = f.context, f.remember
        joined = f"{was} {words}".strip() if words not in was else was
        try:
            finding_service.add_context(db, f, joined[: finding_service.MAX_CONTEXT])
        except finding_service.FindingError:
            continue
        effects.append({"finding": f.id, "do": "context", "was": was, "remember": was_remember})
    touched = {e["finding"] for e in effects}
    turn = ReportTurn(
        kind=SAY, text=text, reply=written.reply or "I rewrote the report.",
        finding_id=next(iter(touched)) if len(touched) == 1 else None, effects=effects,
        before=before, remember=None, by_id=by.id if by else None,
    )  # fmt: skip
    report.turns.append(turn)
    db.flush()
    report_writing.keep(db, report, written.text)
    return turn


def _finding(db: Session, report: Report, finding_id: int) -> Finding | None:
    f = db.get(Finding, finding_id)
    return f if f is not None and f.report_id == report.id else None


def undo(db: Session, report: Report, by: User | None) -> ReportTurn:
    """Undo the newest turn that isn't undone."""
    turn = newest_live(report)
    if turn is None:
        raise TurnError("There's nothing to undo.")
    for e in reversed(turn.effects or []):
        f = _finding(db, report, int(e.get("finding") or 0))
        if f is None:
            continue
        try:
            if e.get("do") == "decision":
                if f.state not in finding_service.UNDECIDED:
                    finding_service.undo(db, f, by)
            elif e.get("do") == "context":
                f.context, f.remember = str(e.get("was") or ""), bool(e.get("remember", True))
            elif e.get("do") == "edit":
                f.edited_title = str(e.get("title") or "")
                f.edited_detail = str(e.get("detail") or "")
        except finding_service.FindingError as exc:
            raise TurnError(str(exc)) from None
    turn.undone = True
    db.flush()
    if turn.kind == SAY:
        report_writing.keep(db, report, turn.before)
        if not turn.before:
            report.written_from = ""
    return turn


def forget_decision(report: Report, finding_id: int) -> None:
    """A finding's decision was undone from its own card: the turn that made it no
    longer has it to undo."""
    for turn in report.turns:
        kept = [
            e
            for e in turn.effects or []
            if not (e.get("finding") == finding_id and e.get("do") == "decision")
        ]
        if kept != (turn.effects or []):
            turn.effects = kept


def set_remember(db: Session, report: Report, turn: ReportTurn, value: bool) -> None:
    """Whether later reports learn from what this turn said."""
    if turn.report_id != report.id or turn.kind != SAY or turn.undone:
        raise TurnError("That can't be changed now.")
    turn.remember = value
    today = duty_service.local_today()
    for e in turn.effects or []:
        f = _finding(db, report, int(e.get("finding") or 0))
        if f is None:
            continue
        if value:
            finding_service.remember_it(f)
        else:
            finding_service.keep_to_this_report(f, today)


def changed_blocks(report: Report) -> set[str]:
    """The paragraphs of the write-up the newest turn changed, to light them up."""
    turn = newest_live(report)
    if turn is None or turn.kind != SAY or not turn.before:
        return set()
    was = {b.strip() for b in turn.before.split("\n\n")}
    return {b.strip() for b in report.draft.split("\n\n") if b.strip() and b.strip() not in was}
