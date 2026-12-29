"""Use cases for reading guides: draft how to read the HOA's adopted budget, check and
edit it, and confirm it (app/services/reading_guides.py). The same calls from the
Reading guides page, the MCP tools and anything else, each in the audit log. Board only:
a guide reads the board's books.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import background as bg
from app.audit import audit
from app.models import Document, ReadingGuide
from app.permissions import Perm
from app.services import reading_guides as svc
from app.usecases.base import Actor, Done, NotFound, UseCaseError

Change = svc.Change


@dataclass(frozen=True)
class GuideRow:
    id: int
    kind: str
    title: str
    version: int
    status: str
    years: tuple[int, ...]
    problems: int
    confirmed_by: str
    confirmed_at: datetime | None
    document_id: int | None


@dataclass(frozen=True)
class BudgetDocument:
    id: int
    title: str
    guide_id: int | None  # its newest guide, if it has one


@dataclass(frozen=True)
class GuideView:
    id: int
    kind: str
    kind_words: str
    title: str
    version: int
    status: str
    error: str
    document_id: int | None
    columns: tuple[dict, ...]
    budget_columns: tuple[str, ...]
    lines: tuple[dict, ...]
    totals: tuple[dict, ...]
    notes: tuple[str, ...]
    problems: tuple[dict, ...]
    confirmed_by: str
    confirmed_at: datetime | None
    replaced_by_id: int | None
    entries: tuple[dict, ...] = ()
    groups: tuple[dict, ...] = ()
    uncovered: tuple[str, ...] = ()
    budget_line_names: tuple[str, ...] = ()
    line_kinds: dict = field(default_factory=lambda: dict(svc.LINE_KIND_WORDS))
    total_kinds: dict = field(default_factory=lambda: dict(svc.TOTAL_KIND_WORDS))
    column_roles: tuple[str, ...] = svc.COLUMN_ROLES


def _row(g: ReadingGuide) -> GuideRow:
    return GuideRow(
        id=g.id,
        kind=g.kind,
        title=g.title,
        version=g.version,
        status=g.status,
        years=tuple(sorted(c["year"] for c in svc.budget_columns(g.data or {}) if c["year"])),
        problems=len(g.problems or []),
        confirmed_by=g.confirmed_by.full_name if g.confirmed_by else "",
        confirmed_at=g.confirmed_at,
        document_id=g.document_id,
    )


def _get(db: Session, guide_id: int) -> ReadingGuide:
    g = db.get(ReadingGuide, guide_id)
    if g is None:
        raise NotFound("There's no such reading guide.")
    return g


def list_guides(db: Session, actor: Actor) -> list[GuideRow]:
    actor.require(Perm.READING_GUIDES)
    rows = db.scalars(
        select(ReadingGuide).order_by(ReadingGuide.updated_at.desc(), ReadingGuide.id.desc())
    )
    return [_row(g) for g in rows]


def budget_documents(db: Session, actor: Actor) -> list[BudgetDocument]:
    """The board's budget documents a guide can be drafted from, newest first."""
    from app.services.helpers import budget as budget_helper

    actor.require(Perm.READING_GUIDES)
    docs = budget_helper._board_documents(db, "finance.budgets", budget_helper._BUDGET, None)
    out = []
    for d in docs[:10]:
        newest = db.scalar(
            select(ReadingGuide.id)
            .where(ReadingGuide.document_id == d.id)
            .order_by(ReadingGuide.version.desc())
        )
        out.append(BudgetDocument(id=d.id, title=d.title or d.filename or "", guide_id=newest))
    return out


def get_guide(db: Session, actor: Actor, guide_id: int) -> GuideView:
    from app.services import account_maps

    actor.require(Perm.READING_GUIDES)
    g = _get(db, guide_id)
    data = g.data or {}
    extra = {}
    if g.kind == svc.ACCOUNT_MAP and g.status != svc.DRAFTING:
        groups, uncovered = account_maps.view(db, data)
        budget, _ = account_maps._budget(db, data)
        extra = {
            "entries": tuple(data.get("entries", [])),
            "groups": tuple(groups),
            "uncovered": tuple(uncovered),
            "budget_line_names": tuple(budget),
        }
    return GuideView(
        id=g.id,
        kind=g.kind,
        kind_words=svc.KINDS.get(g.kind, g.kind),
        title=g.title,
        version=g.version,
        status=g.status,
        error=g.error or "",
        document_id=g.document_id,
        columns=tuple(data.get("columns", [])),
        budget_columns=tuple(c["heading"] for c in svc.budget_columns(data)),
        lines=tuple(data.get("lines", [])),
        totals=tuple(data.get("totals", [])),
        notes=tuple(data.get("notes", [])),
        problems=tuple(g.problems or []),
        confirmed_by=g.confirmed_by.full_name if g.confirmed_by else "",
        confirmed_at=g.confirmed_at,
        replaced_by_id=g.replaced_by_id,
        **extra,
    )


def _draft_now(guide_id: int) -> None:
    """The background half: the model drafts the guide (lambda task "reading-guide")."""
    from app.db import session_factory

    db = session_factory()()
    try:
        svc.run_draft(db, guide_id)
    finally:
        db.close()


def draft(db: Session, actor: Actor, document_id: int, *, start=None) -> Done:
    """Start drafting a guide from a budget document. The model drafts it in the
    background; the guide's page shows it when it's ready."""
    actor.require(Perm.READING_GUIDES)
    allowed = {d.id for d in budget_documents(db, actor)}
    doc = db.get(Document, document_id)
    if doc is None or document_id not in allowed:
        raise NotFound("That isn't one of the board's budget documents.")
    try:
        guide = svc.start(db, actor.user, doc)
    except svc.GuideError as exc:
        raise UseCaseError(str(exc)) from None
    audit(db, "reading_guide.draft", actor=actor.user, target_type="reading_guide",
          target_id=guide.id, ip=actor.ip, document_id=doc.id)  # fmt: skip
    db.commit()
    if not (start or bg.start)("reading-guide", _draft_now, guide_id=guide.id):
        raise UseCaseError("It couldn't start just now. Try again in a minute.")
    return Done("Drafting how to read it. This takes a minute or two; refresh to see it.", guide.id)


def draft_account_map(db: Session, actor: Actor, *, start=None) -> Done:
    """Start drafting which of the manager's report lines go with which budget lines,
    against the confirmed budget guide and the reports read so far."""
    from app.services import account_maps
    from app.services.finances import reports as finance_reports

    actor.require(Perm.READING_GUIDES)
    budget = db.scalar(
        select(ReadingGuide)
        .where(ReadingGuide.kind == svc.BUDGET, ReadingGuide.status == svc.CONFIRMED)
        .order_by(ReadingGuide.confirmed_at.desc(), ReadingGuide.id.desc())
    )
    if budget is None:
        raise UseCaseError("Confirm how to read the adopted budget first.")
    statements = [s for _, s in finance_reports.statements(db)]
    try:
        guide = account_maps.start(db, actor.user, budget, statements)
    except svc.GuideError as exc:
        raise UseCaseError(str(exc)) from None
    audit(db, "reading_guide.draft", actor=actor.user, target_type="reading_guide",
          target_id=guide.id, ip=actor.ip, kind=svc.ACCOUNT_MAP)  # fmt: skip
    db.commit()
    if not (start or bg.start)("reading-guide", _draft_now, guide_id=guide.id):
        raise UseCaseError("It couldn't start just now. Try again in a minute.")
    return Done("Matching the report's lines to the budget. This takes a minute or two.", guide.id)


def edit(db: Session, actor: Actor, guide_id: int, changes: list[Change]) -> Done:
    """Change a draft, or start the confirmed guide's next version with the changes."""
    actor.require(Perm.READING_GUIDES)
    g = _get(db, guide_id)
    if not changes:
        raise UseCaseError("Nothing to change.")
    try:
        target = svc.editable(db, g, actor.user)
        svc.apply(db, target, changes)
    except svc.GuideError as exc:
        db.rollback()
        raise UseCaseError(str(exc)) from None
    audit(db, "reading_guide.edit", actor=actor.user, target_type="reading_guide",
          target_id=target.id, ip=actor.ip, changes=len(changes))  # fmt: skip
    db.commit()
    new = target.id != g.id
    left = len(target.problems or [])
    msg = ("Saved as a new draft version." if new else "Saved.") + (
        f" {left} thing(s) still don't hold up." if left else " Everything checks out."
    )
    return Done(msg, target.id)


def confirm(db: Session, actor: Actor, guide_id: int, *, anyway: bool = False) -> Done:
    actor.require(Perm.READING_GUIDES)
    g = _get(db, guide_id)
    try:
        svc.confirm(db, g, actor.user, anyway=anyway)
    except svc.GuideError as exc:
        raise UseCaseError(str(exc)) from None
    audit(db, "reading_guide.confirm", actor=actor.user, target_type="reading_guide",
          target_id=g.id, ip=actor.ip, problems=len(g.problems or []))  # fmt: skip
    db.commit()
    if g.kind == svc.ACCOUNT_MAP:
        return Done(
            "Confirmed. The monthly finance review matches the report's lines this way from "
            "now on.",
            g.id,
        )
    return Done(
        "Confirmed. The monthly finance review reads the budget this way from now on.", g.id
    )
