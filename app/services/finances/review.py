"""Running the monthly finance review: read each kept report once (in the background on
AWS), then, once every report is read, review the newest month and email the treasurer.

The pieces, in order:

1. intake.scan keeps the reports that reached the inbox.
2. read: the model reads one report (owner pages cut out) into a statement; code cleans it.
3. compose: the adopted budget is read and the report's lines mapped onto it, the board's
   email is searched for approvals, checks.review works out the figures and findings, the
   model writes the take, and the treasurer gets the email. One review per month; only
   the newest month is emailed, and only if its report arrived recently, so a forward of a
   year's reports gives one email, not twelve.

Who gets it: the holders of the Treasurer office, and no one else: not management, owners,
the rest of the board or the admins. With nobody in the office the review waits, and goes
out on the next pass after someone takes it, if its report is still recent.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import (
    ChatUsage,
    Document,
    DocumentAccess,
    DocumentChunk,
    FinanceReport,
    FinanceReview,
    InboundEmail,
    User,
    as_utc,
)
from app.services.finances import assistant, checks, extract, pdfs

log = logging.getLogger(__name__)

KIND = "finance_review"  # the outbox kind: its body isn't kept once sent
STALE = timedelta(minutes=20)
MAX_ATTEMPTS = 3
APPROVAL_DAYS = 200


class ReviewError(Exception):
    pass


def knobs() -> checks.Knobs:
    s = get_settings()
    return checks.Knobs(
        threshold=s.finance_review_threshold,
        over_percent=s.finance_review_over_percent,
        over_floor=s.finance_review_over_floor,
        fiscal_start=s.fiscal_year_start_month,
    )


def _record(db: Session, reply, model_name: str) -> int:
    from app.services.helpers import runs

    model = getattr(reply, "model", "") or model_name
    tin, tout = (
        int(getattr(reply, "input_tokens", 0) or 0),
        int(getattr(reply, "output_tokens", 0) or 0),
    )
    cost = runs.cost_micros(model, tin, tout)
    db.add(
        ChatUsage(user_id=None, model=model, input_tokens=tin, output_tokens=tout, cost_micros=cost)
    )
    return cost


def _model():
    from app.services.helpers import runs

    return runs.get_model()


def _model_name() -> str:
    return get_settings().helper_model


# --- Reading one report -----------------------------------------------------------------


def claim(db: Session, report_id: int) -> FinanceReport | None:
    """Take a report to read, once: a new one, or one stuck reading."""
    now = utcnow()
    done = db.execute(
        update(FinanceReport)
        .where(
            FinanceReport.id == report_id,
            FinanceReport.attempts < MAX_ATTEMPTS,
            or_(
                FinanceReport.status == "new",
                (FinanceReport.status == "reading") & (FinanceReport.started_at < now - STALE),
            ),
        )
        .values(status="reading", started_at=now, attempts=FinanceReport.attempts + 1)
    )
    db.commit()
    return db.get(FinanceReport, report_id) if done.rowcount else None


def read(db: Session, report_id: int, *, model=None) -> FinanceReport | None:
    report = claim(db, report_id)
    if report is None:
        return None
    model = model or _model()
    if model is None:
        report.status, report.error = "failed", "The assistant is off."
        db.commit()
        return report
    try:
        prepared = pdfs.prepare(report.data)
        reply = model.ask(
            model=_model_name(),
            system=extract.SYSTEM_PROMPT,
            prompt=extract.build_prompt(prepared, report.filename),
            schema=extract.schema(),
            pdfs=[prepared.pdf],
            max_tokens=32_000,
        )
        report.cost_micros += _record(db, reply, _model_name())
        report.model = getattr(reply, "model", "") or _model_name()
        statement = extract.clean(reply.data if isinstance(reply.data, dict) else {}, prepared)
        end = checks._d(statement.get("period_end"))
        if end is None:
            raise ReviewError("The report's month couldn't be read.")
        statement["dropped_pages"] = prepared.dropped
        report.statement = statement
        report.period_end = end
        report.status = "read"
        report.read_at = utcnow()
        report.error = ""
    except pdfs.NotAPdf as exc:
        report.status, report.error = "skipped", f"Not readable: {exc}"[:500]
    except Exception as exc:  # the model or the file: kept as the reason, retried later
        log.exception("finance review: reading report %s failed", report_id)
        report.status = "new" if report.attempts < MAX_ATTEMPTS else "failed"
        report.error = f"{type(exc).__name__}: {exc}"[:500]
    db.commit()
    return report


# --- The budget and approvals -----------------------------------------------------------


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
        model=_model_name(),
        system=assistant.BUDGET_PROMPT.format(year=year),
        prompt=assistant.budget_prompt(text, title, latest["lines"]),
        schema=assistant.budget_schema(),
        max_tokens=16_000,
    )
    cost = _record(db, reply, _model_name())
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


# --- Who gets it ------------------------------------------------------------------------


def treasurers(db: Session) -> list[User]:
    from app.services import offices
    from app.services.helpers import delivery

    keys = [o.key for o in offices.offices(db) if "treasurer" in f"{o.key} {o.name}".lower()]
    return delivery.duty_people(db, [f"{offices.PREFIX}{k}" for k in keys]) if keys else []


# --- The review -------------------------------------------------------------------------


def statements(db: Session) -> list[tuple[FinanceReport, dict]]:
    """Each month's statement, oldest first; for a month read twice, the newest report."""
    by_month: dict[str, tuple[FinanceReport, dict]] = {}
    for r in db.scalars(
        select(FinanceReport)
        .where(FinanceReport.status == "read", FinanceReport.period_end.is_not(None))
        .order_by(FinanceReport.received_at, FinanceReport.id)
    ):
        by_month[r.period_end.isoformat()[:7]] = (r, r.statement)
    return [by_month[k] for k in sorted(by_month)]


def pending(db: Session) -> list[int]:
    now = utcnow()
    return list(
        db.scalars(
            select(FinanceReport.id).where(
                FinanceReport.attempts < MAX_ATTEMPTS,
                or_(
                    FinanceReport.status == "new",
                    (FinanceReport.status == "reading") & (FinanceReport.started_at < now - STALE),
                ),
            )
        )
    )


def busy(db: Session) -> bool:
    now = utcnow()
    return bool(
        db.scalar(
            select(FinanceReport.id).where(
                FinanceReport.attempts < MAX_ATTEMPTS,
                or_(
                    FinanceReport.status == "new",
                    (FinanceReport.status == "reading") & (FinanceReport.started_at >= now - STALE),
                ),
            )
        )
    )


def compose(db: Session, *, model=None, send: bool = True) -> FinanceReview | None:
    """Review the newest month, once, when no report is still waiting to be read."""
    if busy(db):
        return None
    held = statements(db)
    if not held:
        return None
    latest_report, latest = held[-1]
    done = db.scalar(
        select(FinanceReview).where(FinanceReview.period_end == latest_report.period_end)
    )
    if done is not None:
        if send and done.sent_at is None and _fresh(latest_report) and treasurers(db):
            deliver(db, done)  # the office was empty when it was written
            db.commit()
        return None
    model = model or _model()
    if model is None:
        return None
    k = knobs()
    end = latest_report.period_end
    year = checks.fiscal_year_start(end, k.fiscal_start).year
    if k.fiscal_start != 1 and end.month >= k.fiscal_start:
        year += 1  # a fiscal year is named for the year it ends in
    budget, cost = map_budget(db, latest, year, model)
    approvals = find_approvals(db, k.threshold)
    figures, flags = checks.review([s for _, s in held], budget, approvals, k)
    figures["budget_title"] = (budget or {}).get("title", "")
    reply = model.ask(
        model=_model_name(),
        system=assistant.TAKE_PROMPT,
        prompt=assistant.take_prompt(figures, flags),
        schema=assistant.take_schema(),
        max_tokens=8_000,
    )
    cost += _record(db, reply, _model_name())
    take = assistant.clean_take(reply.data if isinstance(reply.data, dict) else {}, figures, flags)
    figures["flags"] = flags
    s = get_settings()
    needs = sum(f["level"] == "now" for f in flags)
    asks = sum(f["level"] == "ask" for f in flags)
    if needs:
        tail = f"{needs} thing{'s' if needs != 1 else ''} need{'s' if needs == 1 else ''} you"
    elif asks:
        tail = f"{asks} question{'s' if asks != 1 else ''} for management"
    else:
        tail = "nothing needs you"
    subject = f"{s.hoa_name}: {figures['month']} finances, {tail}"
    review = FinanceReview(
        period_end=end,
        report_id=latest_report.id,
        figures=figures,
        take=take,
        subject=subject,
        cost_micros=cost,
    )
    db.add(review)
    try:
        db.flush()
    except IntegrityError:  # another worker reviewed it meanwhile
        db.rollback()
        return None
    if send and _fresh(latest_report):
        deliver(db, review)
    db.commit()
    return review


def _fresh(report: FinanceReport) -> bool:
    days = get_settings().finance_review_lookback_days
    return as_utc(report.received_at) >= utcnow() - timedelta(days=days)


def deliver(db: Session, review: FinanceReview) -> list[str]:
    from app.email import outbox
    from app.services.finances import view

    people = treasurers(db)
    sent = []
    v = view.build(review.figures, review.take)
    for person in people:
        outbox.enqueue(
            db,
            to=person.email,
            subject=review.subject,
            template="finance_review",
            kind=KIND,
            name=person.full_name or "",
            v=v,
        )
        sent.append(person.email)
    review.sent_to = ", ".join(sent)
    review.sent_at = utcnow() if sent else None
    return sent


def run(db: Session, *, model=None, mailbox=None, background: bool = True) -> str:
    """The worker's step: keep new reports, read them (in the background where there is
    one), and review the newest month once they're read."""
    from app import background as bg
    from app.services.finances import intake
    from app.tenancy import require_community

    if not get_settings().finance_review_enabled:
        return "off"
    kept = intake.scan(db, mailbox=mailbox)
    waiting = pending(db)
    started = 0
    if waiting and background and get_settings().tasks_function_name:
        for rid in waiting:
            started += bg.invoke_task(
                "finance-report", community_id=require_community(), report_id=rid
            )
    if waiting and not started:  # no background, or the hand-off failed: one now
        read(db, waiting[0], model=model)
    review = compose(db, model=model)
    done = review.period_end if review else "-"
    return f"kept {kept}, waiting {len(waiting)}, started {started}, reviewed {done}"


def run_task(db: Session, report_id: int) -> str:
    """The tasks function's job: read one report, then review if it was the last."""
    report = read(db, report_id)
    review = compose(db)
    if review is not None:
        from app.email.outbox import deliver_pending

        deliver_pending(db)
    return (
        f"{report.status if report else 'taken'}; reviewed {review.period_end if review else '-'}"
    )
