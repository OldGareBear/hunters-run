"""The calculations an automation can read on the newest monthly report: the report's
lines mapped to the adopted budget, year to date; cash, reconciliations and runway;
payments matched to the board's approvals; reserves and arrears totals; and what the
code found worth raising. Worked out once a month and kept, so every automation that
reads them, and every run, sees the same figures.

Numbers come from code (checks.py). The model only reads the adopted budget into lines
and says which report line belongs to which (assistant.py), and code checks that too.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import Document, DocumentAccess, DocumentChunk, FinanceReview, InboundEmail, as_utc
from app.services.finances import assistant, checks, reports

APPROVAL_DAYS = 200


def knobs() -> checks.Knobs:
    s = get_settings()
    return checks.Knobs(
        threshold=s.finance_review_threshold,
        over_percent=s.finance_review_over_percent,
        over_floor=s.finance_review_over_floor,
        fiscal_start=s.fiscal_year_start_month,
    )


def adopted_budget(db: Session) -> tuple[str, str] | None:
    """The newest adopted budget among the board's documents: (title, text)."""
    from app.services.helpers import budget as budget_helper

    docs = budget_helper._board_documents(db, "finance.budgets", budget_helper._BUDGET, None)
    for doc in docs[:3]:
        text = budget_helper._text(db, doc, 60_000)
        if text.strip():
            return doc.title or doc.filename, text
    return None


def map_budget(db: Session, latest: dict, year: int, model) -> tuple[dict | None, int]:
    found = adopted_budget(db)
    if found is None or not latest.get("lines"):
        return None, 0
    title, text = found
    reply = model.ask(
        model=reports._model_name(),
        system=assistant.BUDGET_PROMPT.format(year=year),
        prompt=assistant.budget_prompt(text, title, latest["lines"]),
        schema=assistant.budget_schema(),
        max_tokens=16_000,
    )
    cost = reports._record(db, reply, reports._model_name())
    budget = assistant.clean_budget(
        reply.data if isinstance(reply.data, dict) else {}, text, year, latest["lines"]
    )
    if not budget["lines"]:
        return None, cost
    budget["title"] = title
    return budget, cost


_APPROVE = re.compile(r"approv", re.I)
_AMOUNT = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*\.\d{2}|\d+\.\d{2})")
_DATE = re.compile(r"(?:Date|Sent):\s*(?:\w+,\s*)?(\d{4}-\d{2}-\d{2}|\w+ \d{1,2}, \d{4})")


def _parse_date(text: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def approvals_in(text: str, default: date | None, threshold: int) -> list[dict]:
    """Amounts at or over the threshold asked to be, or said to be, approved in an email's
    text, each with the date of the message it sits in."""
    out = []
    for m in _APPROVE.finditer(text):
        window = text[max(0, m.start() - 500) : m.end() + 500]
        before = text[: m.start()]
        dates = list(_DATE.finditer(before))
        when = _parse_date(dates[-1].group(1)) if dates else None
        for a in _AMOUNT.finditer(window):
            amount = float(a.group(1).replace(",", ""))
            if amount >= threshold:
                out.append({"date": (when or default or date.min).isoformat(), "amount": amount})
    return out


def find_approvals(db: Session, threshold: int) -> list[dict]:
    """Approvals the board's email shows, from kept email and the board's email documents.
    Only dates and amounts come out of it: never who wrote or what else it said."""
    since = utcnow() - timedelta(days=APPROVAL_DAYS)
    found: list[dict] = []
    for e in db.scalars(
        select(InboundEmail).where(
            InboundEmail.received_at >= since, InboundEmail.body.ilike("%approv%")
        )
    ):
        when = as_utc(e.sent_at or e.received_at).date()
        found += approvals_in(f"{e.subject}\n{e.body}", when, threshold)
    board = select(DocumentAccess.document_id).where(DocumentAccess.role == "board")
    rows = db.execute(
        select(DocumentChunk.text, Document.doc_date)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(
            Document.deleted_at.is_(None),
            Document.id.in_(board),
            DocumentChunk.text.ilike("%approv%"),
        )
        .limit(600)
    ).all()
    for text, doc_date in rows:
        found += approvals_in(text, doc_date, threshold)
    unique = {(a["date"], round(a["amount"], 2)): a for a in found}
    return sorted(unique.values(), key=lambda a: a["date"])


def for_latest(db: Session, *, model=None) -> FinanceReview | None:
    """The newest month's figures and findings: worked out the first time anything asks,
    then kept. None while a report is still being read, or with none read yet."""
    report = reports.latest(db)
    if report is None:
        return None
    done = db.scalar(select(FinanceReview).where(FinanceReview.period_end == report.period_end))
    if done is not None:
        return done
    model = model or reports._model()
    if model is None:
        return None
    held = reports.statements(db)
    latest = held[-1][1]
    k = knobs()
    end = report.period_end
    year = checks.fiscal_year_start(end, k.fiscal_start).year
    if k.fiscal_start != 1 and end.month >= k.fiscal_start:
        year += 1  # a fiscal year is named for the year it ends in
    budget, cost = map_budget(db, latest, year, model)
    figures, flags = checks.review([s for _, s in held], budget, find_approvals(db, k.threshold), k)
    figures["budget_title"] = (budget or {}).get("title", "")
    figures["threshold"] = k.threshold
    figures["flags"] = flags
    row = FinanceReview(period_end=end, report_id=report.id, figures=figures, cost_micros=cost)
    db.add(row)
    try:
        db.flush()
    except IntegrityError:  # another pass worked it out meanwhile
        db.rollback()
        return db.scalar(select(FinanceReview).where(FinanceReview.period_end == end))
    db.commit()
    return row
