"""Reports an automation keeps: a draft of what it found, for people to work through.

An automation that "keeps a report" (scheduled_automations.KEEP_REPORT) makes one each
time it runs: its findings (worked out by code: app/services/findings.py), for the
report's owner and editors to decide. The owner is one of the groups the automation
reaches, the first board office it emails (the Treasurer, for the finance review), else
the board. The owner can let more roles edit: the board as a whole, another office, or
management when nothing it reads is board-only.

Who sees a draft: only its owner and editors. Nothing here sends anything; the email the
automation sends links to the report, which needs signing in. Publishing a version,
choosing who sees it and sharing it by email: app/services/report_publishing.py.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Automation, AutomationRun, Report, User
from app.permissions import Role
from app.services import automation_reads as reads
from app.services import findings
from app.services import offices as office_service

BOARD_SIDE = (Role.BOARD.value, Role.ADMIN.value)
MAX_TITLE = 300


class ReportError(ValueError):
    """What to fix, in plain words."""


def owner_for(recipients: list[str] | tuple[str, ...]) -> str | None:
    """Who a report is for: the first board office the automation reaches, else the
    board. None when it reaches neither (a report never belongs to management alone)."""
    groups = list(recipients or [])
    for g in groups:
        if reads.is_office(g):
            return g
    return reads.BOARD if reads.BOARD in groups else None


def holds(user: User | None, group: str) -> bool:
    """Whether this person is in the group a report names: the board (board members and
    administrators), management, or whoever holds a board office now."""
    if user is None or not user.is_active:
        return False
    if group == reads.BOARD:
        return user.role in BOARD_SIDE
    if group == reads.MANAGEMENT:
        return user.role == Role.MANAGEMENT.value
    if reads.is_office(group):
        return user.role in BOARD_SIDE and group[len(reads.OFFICE) :] in (user.offices or [])
    return False


def is_owner(user: User | None, report: Report) -> bool:
    return holds(user, report.owner)


def may_edit(user: User | None, report: Report) -> bool:
    return is_owner(user, report) or any(holds(user, g) for g in report.editors or [])


def group_name(db: Session, group: str) -> str:
    if group == reads.BOARD:
        return "All board members"
    if group == reads.MANAGEMENT:
        return "Management"
    labels = office_service.labels(db)
    return labels.get(group) or group[len(reads.OFFICE) :].replace("-", " ").title()


def _board_only(auto: Automation | None) -> bool:
    return any(r in reads.BOARD_ONLY for r in (auto.reads if auto else []) or [])


def editor_choices(db: Session, report: Report) -> list[tuple[str, str]]:
    """The roles the owner may let edit: the board, each board office, and management
    only when nothing the automation reads is board-only."""
    choices = [(reads.BOARD, group_name(db, reads.BOARD))]
    choices += [(g, n) for g, n in office_service.labels(db).items() if g != report.owner]
    if not _board_only(report.automation):
        choices.append((reads.MANAGEMENT, group_name(db, reads.MANAGEMENT)))
    return choices


def set_editors(db: Session, report: Report, groups: list[str]) -> None:
    allowed = {g for g, _ in editor_choices(db, report)}
    wanted = [g for g in dict.fromkeys(groups) if g != report.owner]
    if set(wanted) - allowed:
        raise ReportError(
            "Only the board, a board office or (for a report with nothing board-only in it) "
            "management can edit a report."
        )
    report.editors = wanted


def visible_to(db: Session, user: User | None) -> list[Report]:
    """The reports this person may edit, newest first."""
    rows = db.scalars(
        select(Report)
        .where(Report.replaced_by_id.is_(None))
        .order_by(Report.created_at.desc(), Report.id.desc())
    )
    return [r for r in rows if may_edit(user, r)]


def readable_by(db: Session, user: User | None) -> list[Report]:
    """The reports this person may edit or read a published version of, newest first."""
    from app.services import report_publishing

    rows = db.scalars(
        select(Report)
        .where(Report.replaced_by_id.is_(None))
        .order_by(Report.created_at.desc(), Report.id.desc())
    )
    return [r for r in rows if report_publishing.may_view(user, r)]


def url(report: Report) -> str:
    return f"{get_settings().base_url.rstrip('/')}/reports/{report.id}"


def period_of(run: AutomationRun, context: str = "") -> str:
    """What a report is about: the occurrence its run was for, as the schedule names it
    ("the monthly financial report for October 2026"), so a run again for the same
    occurrence (Run now, or a late report changing the month) refreshes the same report
    rather than making another. A run with no such name has a report of its own."""
    return (f"for:{context}" if context else run.message_key)[:500]


def current(db: Session, report: Report) -> Report:
    """The report that replaced this one, if any (one hop is all there is)."""
    if report.replaced_by_id:
        newer = db.get(Report, report.replaced_by_id)
        if newer is not None:
            return newer
    return report


def keep_for_run(
    db: Session,
    auto: Automation,
    run: AutomationRun,
    reading: reads.Reading,
    context: str = "",
    raised: list[dict] | None = None,
) -> Report | None:
    """The report for this run, made or refreshed with what code found in what it read,
    then the matters the run's email raised of its own (`raised`), after code's. None
    when the automation reaches no one a report can belong to."""
    owner = owner_for(auto.recipients or [])
    if owner is None:
        return None
    flags = [f for s in reading.sources for f in s.findings] + list(raised or [])
    period = period_of(run, context)
    report = db.scalar(
        select(Report).where(Report.automation_id == auto.id, Report.period == period)
    )
    if report is None:
        title = f"{auto.name}: {context}" if context else auto.name
        report = Report(
            automation_id=auto.id, run_id=run.id, period=period,
            title=title[:MAX_TITLE], owner=owner, editors=[], status="draft",
        )  # fmt: skip
        db.add(report)
        db.flush()
    else:
        report.run_id = run.id
        report.owner = owner
    findings.raise_for(db, report, flags)
    from app.services import report_publishing  # builds on this module

    report_publishing.ensure_publish_duty(db, report)
    return report
