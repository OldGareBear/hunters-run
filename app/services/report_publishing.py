"""Publishing a report: its draft, versions kept as they were, who sees them, and sharing
one by email. Nothing here is particular to one kind of report: any automation that keeps
a report (app/services/reports.py) gets it.

- The draft is built from the report's findings as its editors left them: what needs the
  board, what's being done (the todos and duties made from findings), FYI (explained ones,
  with their reasons), then the owner's own note, word for word. Rejected and resolved
  findings are left out, and the words don't say that anything was. Editors can change
  the draft by hand; refreshing it from the findings then asks first.
- Publishing freezes a version and sends nothing. A change after that opens a new draft,
  and the next publish is version 2, with what changed worked out by code from each
  finding's state.
- Who sees the newest version, besides the owner and editors: nobody else, the board, or
  the board and management (management only when nothing the automation reads is
  board-only). The owner sets it.
- Sharing: the owner emails the newest version to a group (the board, a board office, or
  management where allowed). Version 1 goes whole; a later version goes as what changed.
  The subject starts with the community's name. Only portal groups, never an address.
- A one-time duty reminds the owner to publish, due PUBLISH_DAYS after the report is made,
  and it's marked done when the first version is published.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import AutomationRun, Duty, DutyInstance, Finding, Report, ReportVersion, User
from app.services import automation_reads as reads
from app.services import duties as duty_service
from app.services import findings as finding_service
from app.services import reports as report_service

EDITORS, BOARD, BOARD_MANAGEMENT = "editors", "board", "board_management"
VISIBILITY = {
    EDITORS: "Only its owner and editors",
    BOARD: "All board members",
    BOARD_MANAGEMENT: "The board and management",
}
PUBLISH_DAYS = 7
MAX_DRAFT = 20_000
MAX_NOTE = 2_000


class PublishError(ValueError):
    """What to fix, in plain words."""


# --- Who sees it -------------------------------------------------------------------------


def visibility_choices(report: Report) -> list[tuple[str, str]]:
    board_only = report_service._board_only(report.automation)
    return [(k, v) for k, v in VISIBILITY.items() if not (board_only and k == BOARD_MANAGEMENT)]


def may_view(user: User | None, report: Report) -> bool:
    """Whether this person may read the newest published version."""
    if report_service.may_edit(user, report):
        return True
    if not report.versions:
        return False
    if report.visibility == BOARD:
        return report_service.holds(user, reads.BOARD)
    if report.visibility == BOARD_MANAGEMENT:
        return report_service.holds(user, reads.BOARD) or report_service.holds(
            user, reads.MANAGEMENT
        )
    return False


def set_visibility(report: Report, visibility: str) -> None:
    if visibility not in dict(visibility_choices(report)):
        raise PublishError("Pick who sees it: only its editors, the board, or (where allowed) "
                           "the board and management.")  # fmt: skip
    report.visibility = visibility


# --- The draft ---------------------------------------------------------------------------


def _owner_label(db: Session, duty: Duty) -> str:
    names = duty_service.assignee_choices(db).names()
    return ", ".join(duty_service.owner_label(o, names) for o in duty.owners or [])


DRAFT_SECTIONS = (
    ("now", "What needs the board now"),
    ("ask", "Questions for management"),
    ("info", "For information"),
)


def _sentence(text: str) -> str:
    """The words as a sentence: one full stop, never two."""
    text = text.strip()
    return text if text[-1:] in ".!?" else text + "."


@dataclass(frozen=True)
class Block:
    """One piece of a report's words laid out: a heading, a paragraph or a list."""

    kind: str  # heading | paragraph | list
    text: str = ""
    items: tuple[str, ...] = ()


def blocks(text: str) -> list[Block]:
    """A report's words (paragraphs, "## " headings and "- " lists, the only markup a
    write-up uses) as blocks to lay out, for a page or for paper."""
    out: list[Block] = []
    kind, held = "", []  # the block being gathered: paragraph lines, or list items
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("#"):
            this, words = "heading", line.lstrip("#").strip()
        elif line.startswith(("- ", "* ")):
            this, words = "list", line[2:].strip()
        else:
            this, words = ("paragraph" if line else ""), line
        if this != kind or this in ("", "heading"):
            if held:
                out.append(_block(kind, held))
            kind, held = this, []
        if words:
            held.append(words)
    if held:
        out.append(_block(kind, held))
    return out


def _block(kind: str, held: list[str]) -> Block:
    if kind == "list":
        return Block("list", items=tuple(held))
    return Block(kind, " ".join(held))


def build_draft(db: Session, report: Report) -> str:
    """Plain words from the findings as the editors left them, for when the model can't
    write the report (report_writing writes it otherwise)."""
    live = [f for f in report.findings if f.state != finding_service.RESOLVED and not f.held]
    open_ = [f for f in live if f.state == finding_service.OPEN]
    doing = [f for f in live if f.state in (finding_service.TODO, finding_service.DUTY)]
    explained = [f for f in live if f.state == finding_service.EXPLAINED]

    def line(f: Finding) -> str:
        detail = finding_service.shown_detail(f)
        out = f"- {_sentence(finding_service.shown_title(f))}" + (f" {detail}" if detail else "")
        return out + (f" {f.context}" if f.context else "")

    parts = [report.title]
    run = db.get(AutomationRun, report.run_id) if report.run_id else None
    if run and (run.headline or run.facts):
        parts.append(run.headline or str(run.facts[0]))
    for level, heading in DRAFT_SECTIONS:  # the most pressing first, each under its own head
        mine = sorted((f for f in open_ if f.level == level), key=lambda f: f.position)
        if mine:
            parts.append(f"## {heading}\n" + "\n".join(line(f) for f in mine))
    if doing:
        rows = []
        for f in doing:
            duty = db.get(Duty, f.duty_id) if f.duty_id else None
            if duty is None:
                rows.append(f"- {_sentence(finding_service.shown_title(f))}")
                continue
            how = (
                "repeats " + duty.repeat
                if duty.repeat != "none"
                else f"due {duty.first_due:%B %-d}"
            )
            rows.append(f"- {duty.title}: for {_owner_label(db, duty)}, {how}.")
        parts.append("## What's being done\n" + "\n".join(rows))
    from app.services import report_writing

    by_board = report_writing.explained_by_board(report)
    if explained or by_board:
        rows = []
        for f in explained:
            e = f.explanation or {}
            why = f": {e['reason']}" if e.get("reason") else ""
            rows.append(f"- {_sentence(finding_service.shown_title(f).rstrip('.') + why)}")
        for f in by_board:  # the board's own explanation, in its words
            rows.append(f"- {_sentence(finding_service.shown_title(f))} {_sentence(f.note)}")
        parts.append("## Worth knowing\n" + "\n".join(rows))
    if report.owner_note.strip():
        name = report_service.group_name(db, report.owner)
        parts.append(f"## A note from the {name}\n{report.owner_note.strip()}")
    if len(parts) == 1:
        parts.append("Nothing needed the board this time.")
    return "\n\n".join(parts)


def refresh_draft(db: Session, report: Report, *, force: bool = False) -> None:
    if report.draft_edited and not force:
        raise PublishError(
            "The draft was changed by hand. Refresh it anyway to replace those changes."
        )
    report.draft = build_draft(db, report)[:MAX_DRAFT]
    report.draft_edited = False


def save_draft(report: Report, text: str | None = None, owner_note: str | None = None) -> None:
    """Change the draft's words by hand, or the owner's note (which the draft then
    carries when it's refreshed)."""
    if owner_note is not None:
        if len(owner_note) > MAX_NOTE:
            raise PublishError(f"Keep the note to {MAX_NOTE} characters.")
        report.owner_note = owner_note.strip()
    if text is not None:
        text = text.strip()
        if not text:
            raise PublishError("The draft can't be empty. Refresh it from the findings instead.")
        if len(text) > MAX_DRAFT:
            raise PublishError("That's too long for a report.")
        report.draft, report.draft_edited = text, True


def draft_text(db: Session, report: Report) -> str:
    return report.draft or build_draft(db, report)


# --- Publishing --------------------------------------------------------------------------


def _states(report: Report) -> list[dict]:
    return [
        {"key": f.key, "title": finding_service.shown_title(f), "state": f.state}
        for f in report.findings
        if not f.held
    ]


STATE_WORDS = {
    finding_service.OPEN: "raised",
    finding_service.EXPLAINED: "explained",
    finding_service.TODO: "made a todo",
    finding_service.DUTY: "made a duty",
    finding_service.REJECTED: "set aside",
    finding_service.RESOLVED: "resolved",
}


def changes_between(before: list[dict], after: list[dict]) -> list[str]:
    """What changed from one version to the next, in words, from each finding's state."""
    was = {f["key"]: f for f in before}
    out = []
    for f in after:
        old = was.get(f["key"])
        if old is None:
            out.append(f"New: {f['title']}.")
        elif old["state"] != f["state"]:
            out.append(f"{f['title']}: now {STATE_WORDS.get(f['state'], f['state'])}.")
    gone = {f["key"] for f in after}
    out += [f"No longer in it: {f['title']}." for f in before if f["key"] not in gone]
    return out


def publish(db: Session, report: Report, by: User | None, *, model=None) -> ReportVersion:
    """Freeze the draft as the next version, written up again first if the findings or
    what's been said changed since it was written. Sends nothing."""
    from app.services import report_writing

    if report_writing.is_behind(db, report):
        try:
            if not report_writing.write_up(db, report, model=model):
                report_writing.keep(db, report, build_draft(db, report))
        except report_writing.WritingError:
            raise PublishError(
                "Hunter couldn't work your latest changes into the report just now, "
                "so it wasn't published. Try again in a minute."
            ) from None
    text = draft_text(db, report).strip()
    states = _states(report)
    last = report.versions[-1] if report.versions else None
    if last is not None and last.text == text and last.findings == states:
        raise PublishError("Nothing has changed since the last version.")
    run = db.get(AutomationRun, report.run_id) if report.run_id else None
    version = ReportVersion(
        report=report, number=(last.number + 1) if last else 1, text=text,
        tables=list(run.tables or []) if run else [], findings=states,
        changes=changes_between(last.findings, states) if last else [], shared=[],
        published_by_id=by.id if by else None, published_at=utcnow(),
    )  # fmt: skip
    db.add(version)
    report.status = "published"
    if report.publish_duty_id:
        duty = db.get(Duty, report.publish_duty_id)
        if (
            duty is not None
            and db.scalar(select(DutyInstance).where(DutyInstance.duty_id == duty.id)) is None
        ):
            duty_service.mark_done(
                db, duty, duty.first_due, by=by, today=duty_service.local_today(),
                note=f"Published version {version.number}.",
            )  # fmt: skip
    db.flush()
    return version


def ensure_publish_duty(db: Session, report: Report) -> None:
    """A one-time duty for the owner to publish the report, due PUBLISH_DAYS after it's
    made, so a report nobody has worked through comes up in the weekly email."""
    if report.publish_duty_id or report.versions:
        return
    title = f"Publish {report.title}"[:200]
    if db.scalar(select(Duty).where(Duty.title.ilike(title))) is not None:
        return
    due = duty_service.local_today() + timedelta(days=PUBLISH_DAYS)
    duty = duty_service.save(
        db,
        duty_service.DutyFields(
            title=title, owners=[report.owner], first_due=due,
            details=f"Work through its findings and publish it: {report_service.url(report)}",
        ),
        by=None,
    )  # fmt: skip
    db.flush()
    report.publish_duty_id = duty.id


# --- Sharing -----------------------------------------------------------------------------


def share_choices(db: Session, report: Report) -> list[tuple[str, str]]:
    """The groups the owner may email a version to."""
    choices = [(reads.BOARD, report_service.group_name(db, reads.BOARD))]
    from app.services import offices as office_service

    choices += list(office_service.labels(db).items())
    if not report_service._board_only(report.automation):
        choices.append((reads.MANAGEMENT, report_service.group_name(db, reads.MANAGEMENT)))
    return choices


def _addresses(db: Session, group: str) -> list[str]:
    from app.services import scheduled_automations as sched

    if group == reads.BOARD:
        return sched.board_list(db)
    if group == reads.MANAGEMENT:
        return sched.auto_svc.management_list(db)
    return sched.office_list(db, group)


def share(db: Session, report: Report, by: User | None, group: str) -> int:
    """Email the newest version to a group. Returns how many it went to."""
    from app.email.outbox import enqueue

    if not report.versions:
        raise PublishError("Publish a version first.")
    if group not in dict(share_choices(db, report)):
        raise PublishError("Pick a group to share it with.")
    version = report.versions[-1]
    to = _addresses(db, group)
    if not to:
        raise PublishError("There's nobody on the portal in that group.")
    s = get_settings()
    who_sees = may_view_group(report, group)
    subject = f"{s.management_prefix}: {report.title}"
    if version.number > 1:
        subject += f" (version {version.number})"
    enqueue(
        db, to=", ".join(to), subject=subject[:300], template="report_share", kind="report_share",
        hoa_name=s.hoa_name, title=report.title, number=version.number,
        text=version.text if version.number == 1 else "", changes=list(version.changes),
        tables=list(version.tables) if version.number == 1 else [],
        url=report_service.url(report) if who_sees else "",
        sender=(by.full_name or by.email) if by else "",
    )  # fmt: skip
    version.shared = [
        *(version.shared or []),
        {"group": group, "on": utcnow().date().isoformat(), "by": by.id if by else None},
    ]
    return len(to)


def may_view_group(report: Report, group: str) -> bool:
    """Whether everyone in a group can open the report on the portal, for the link."""
    if group == report.owner or group in (report.editors or []):
        return True
    if report.visibility == BOARD:
        return group == reads.BOARD or reads.is_office(group)
    if report.visibility == BOARD_MANAGEMENT:
        return True
    return False
