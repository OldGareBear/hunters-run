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
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import FinanceReview, InboundEmail, as_utc
from app.services.finances import assistant, checks, reports

APPROVAL_DAYS = 200
# Raise when the calculations change, so a month already worked out is worked out again
# (its next run reads the new figures; a run already sent isn't sent again by this).
CALC_VERSION = 2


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


# An approval is a message that asks the board to approve a bill or says it's approved:
# the word "approve" (never "approved budget") with a bill-like word in the same message.
_APPROVE = re.compile(r"\bapprov(?:e|ed|al|es|ing)\b(?!\s+(?:\d{4}\s+)?budget)", re.I)
_BILL = re.compile(
    r"\b(?:invoice|payment|pay|paid|bill|check|cheque|proposal|quote|estimate|contract|"
    r"work order|vendor)s?\b",
    re.I,
)
_AMOUNT = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{2})?(?![\d,])")
_NEAR = 400  # how far from the approval words an amount may sit
SAME_BILL_DAYS = 30  # the same amount again this soon is the same bill (a request, then a yes)


def approvals_in(text: str, when: date | None, threshold: int) -> list[dict]:
    """Amounts at or over the threshold that one message asks the board to approve, or
    says it approves: amounts near the approval words, in a message that also speaks of a
    bill, never on a line about a budget. Only the message's own words count, so the
    caller passes it with quoted earlier messages cut (email_index.without_quote)."""
    if when is None or not _BILL.search(text):
        return []
    out, seen = [], set()
    for m in _APPROVE.finditer(text):
        lo, hi = max(0, m.start() - _NEAR), m.end() + _NEAR
        for a in _AMOUNT.finditer(text, lo, hi):
            line_start = text.rfind("\n", 0, a.start()) + 1
            line_end = text.find("\n", a.end())
            line = text[line_start : line_end if line_end >= 0 else len(text)]
            if re.search(r"budget", line, re.I):
                continue
            amount = round(float(a.group(1).replace(",", "") + (a.group(2) or "")), 2)
            if amount >= threshold and amount not in seen:
                seen.add(amount)
                out.append({"date": when.isoformat(), "amount": amount})
    return out


def one_per_bill(found: list[dict]) -> list[dict]:
    """The same amount within SAME_BILL_DAYS is one bill (the ask and the yes, or the
    same email kept twice): kept once, at its latest date."""
    out: list[dict] = []
    for a in sorted(found, key=lambda x: x["date"]):
        prev = next(
            (
                o
                for o in out
                if abs(o["amount"] - a["amount"]) < 0.01
                and (date.fromisoformat(a["date"]) - date.fromisoformat(o["date"])).days
                <= SAME_BILL_DAYS
            ),
            None,
        )
        if prev is not None:
            prev["date"] = a["date"]
        else:
            out.append(dict(a))
    return sorted(out, key=lambda x: x["date"])


def find_approvals(db: Session, threshold: int) -> list[dict]:
    """Approvals the board's email shows: each kept email's own words (quoted earlier
    messages cut), never documents, whose tables (a budget's "approved" column) aren't
    approvals. Only dates and amounts come out of it: never who wrote or what else it said."""
    from app.services.email_index import without_quote

    since = utcnow() - timedelta(days=APPROVAL_DAYS)
    found: list[dict] = []
    for e in db.scalars(
        select(InboundEmail).where(
            InboundEmail.received_at >= since, InboundEmail.body.ilike("%approv%")
        )
    ):
        when = as_utc(e.sent_at or e.received_at).date()
        found += approvals_in(f"{e.subject}\n{without_quote(e.body)}", when, threshold)
    return one_per_bill(found)


def for_latest(db: Session, *, model=None) -> FinanceReview | None:
    """The newest month's figures and findings: worked out the first time anything asks,
    then kept. None while a report is still being read, or with none read yet."""
    report = reports.latest(db)
    if report is None:
        return None
    done = db.scalar(select(FinanceReview).where(FinanceReview.period_end == report.period_end))
    if done is not None and (done.figures or {}).get("version") == CALC_VERSION:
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
    figures["version"] = CALC_VERSION
    if done is not None:  # worked out by older calculations: replaced in place
        done.report_id, done.figures = report.id, figures
        done.cost_micros = (done.cost_micros or 0) + cost
        db.commit()
        return done
    row = FinanceReview(period_end=end, report_id=report.id, figures=figures, cost_micros=cost)
    db.add(row)
    try:
        db.flush()
    except IntegrityError:  # another pass worked it out meanwhile
        db.rollback()
        return db.scalar(select(FinanceReview).where(FinanceReview.period_end == end))
    db.commit()
    return row
