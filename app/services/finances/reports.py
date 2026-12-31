"""Management's monthly financial reports, kept from the board's email and read.

When an automation needs them (one that runs when a report arrives, or reads one), the
worker's pass keeps the report PDFs that reached the inbox from a board member or
management (intake), and each is read once, in the background where there is one:
owner pages are cut out (pdfs), the report is split into its sections, and the model
copies each section's figures into a short form of its own, all at once (extract.pieces),
which code merges and checks against the PDF's own text (extract). What's kept is the
read statement; the calculations on it are in calculate.py, and what an automation reads
of both is in sources.py.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import FinanceReport, as_utc
from app.services.finances import checks, extract, pdfs

log = logging.getLogger(__name__)

STALE = timedelta(minutes=20)
MAX_ATTEMPTS = 3


class ReadError(Exception):
    pass


def knobs() -> checks.Knobs:
    s = get_settings()
    return checks.Knobs(
        threshold=s.finance_review_threshold,
        over_percent=s.finance_review_over_percent,
        over_floor=s.finance_review_over_floor,
        fiscal_start=s.fiscal_year_start_month,
        budget_level=s.finance_review_budget_level,
        unit_floor=s.finance_review_unit_floor,
    )


def _record(db: Session, reply, model_name: str) -> int:
    from app.services.helpers import runs

    return runs.record_usage(db, reply, model_name)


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
        parts, failed = read_pieces(prepared, report.filename, model)
        for reply in parts.values():
            report.cost_micros += _record(db, reply, _model_name())
            report.model = getattr(reply, "model", "") or _model_name()
        if failed and (report.attempts < MAX_ATTEMPTS or "summary" in failed):
            # Try the whole report again rather than keep a month with a piece missing;
            # on the last try, keep what was read and say what wasn't.
            raise ReadError("couldn't read " + "; ".join(f"{k}: {e}" for k, e in failed.items()))
        data = extract.merge(
            {k: r.data if isinstance(r.data, dict) else {} for k, r in parts.items()}
        )
        data["notes"] = [
            *(f"The report's {pdfs.SECTIONS[k]} couldn't be read." for k in failed),
            *(data.get("notes") or []),
        ]
        statement = extract.clean(data, prepared)
        end = checks._d(statement.get("period_end"))
        if end is None:
            raise ReadError("The report's month couldn't be read.")
        statement["dropped_pages"] = prepared.dropped
        statement["units"] = prepared.units
        statement["units_version"] = pdfs.UNITS_VERSION
        report.statement = statement
        report.period_end = end
        report.status = "read"
        report.read_at = utcnow()
        report.error = ""
    except pdfs.NotAPdf as exc:
        report.status, report.error = "skipped", f"Not readable: {exc}"[:500]
    except Exception as exc:  # the model or the file: kept as the reason, retried later
        log.exception("finance reports: reading report %s failed", report_id)
        report.status = "new" if report.attempts < MAX_ATTEMPTS else "failed"
        report.error = f"{type(exc).__name__}: {exc}"[:500]
    db.commit()
    return report


def read_pieces(prepared: pdfs.Prepared, filename: str, model) -> tuple[dict, dict]:
    """Ask the model for each piece of the report at once, each with its own form and
    answer limit (streamed by the helper). Returns the replies by section, and why each
    piece that failed did."""
    from concurrent.futures import ThreadPoolExecutor

    def ask(section: pdfs.Section):
        return model.ask(
            model=_model_name(),
            system=extract.system_for(section.key),
            prompt=extract.build_prompt(prepared, filename, section),
            schema=extract.section_schema(section.key),
            pdfs=[section.pdf] if section.pdf else None,
            max_tokens=extract.MAX_TOKENS[section.key],
            reading=True,
        )

    pieces = extract.pieces(prepared)
    parts, failed = {}, {}
    with ThreadPoolExecutor(max_workers=max(1, len(pieces))) as pool:
        futures = {s.key: pool.submit(ask, s) for s in pieces}
        for key, future in futures.items():
            try:
                parts[key] = future.result()
            except Exception as exc:  # one piece's failure is reported with the rest
                log.warning("finance reports: reading the %s of %s failed: %s", key, filename, exc)
                failed[key] = f"{type(exc).__name__}: {exc}"[:200]
    return parts, failed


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


def with_units(db: Session, held: list[tuple[FinanceReport, dict]]) -> list[dict]:
    """The statements with each unit's balance (pdfs.unit_rows), read by code off the
    report's own file for a report read before units were kept, or read by an older
    version of the unit reader, and kept from then on."""
    out = []
    changed = False
    for r, s in held:
        if (s or {}).get("units_version") != pdfs.UNITS_VERSION and r.data:
            try:
                texts = pdfs.page_texts(r.data)
            except pdfs.NotAPdf:
                texts = []
            units = pdfs.unit_rows(texts, pdfs.owner_pages(texts))
            s = {**(s or {}), "units": units, "units_version": pdfs.UNITS_VERSION}
            r.statement = s
            changed = True
        out.append(s)
    if changed:
        db.commit()
    return out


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


def latest(db: Session) -> FinanceReport | None:
    """The newest month's report, once every report waiting has been read."""
    if busy(db):
        return None
    held = statements(db)
    return held[-1][0] if held else None


def month_before(db: Session, report: FinanceReport) -> FinanceReport | None:
    """The read report for the month before this one, if the portal has it."""
    if report.period_end is None:
        return None
    first = report.period_end.replace(day=1)
    prior = (first - timedelta(days=1)).isoformat()[:7]
    for r, _ in statements(db):
        if r.period_end.isoformat()[:7] == prior:
            return r
    return None


def fresh(report: FinanceReport) -> bool:
    """Whether it arrived recently enough to act on (a year's old reports forwarded at
    once are read for the trend, but only a recent one starts anything)."""
    days = get_settings().finance_review_lookback_days
    return as_utc(report.received_at) >= utcnow() - timedelta(days=days)


def run(db: Session, *, model=None, mailbox=None, background: bool = True) -> str:
    """The worker's step: keep new reports from the inbox, and read them (in the
    background where there is one)."""
    from app import background as bg
    from app.services.finances import intake
    from app.tenancy import require_community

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
    return f"kept {kept}, waiting {len(waiting)}, started {started}"


def run_task(db: Session, report_id: int) -> str:
    """The tasks function's job: read one report; when it was the last one waiting, run
    the automations that were waiting for it, rather than leave them to the next pass."""
    report = read(db, report_id)
    ran = ""
    if not busy(db):
        from app.email.outbox import deliver_pending
        from app.services import scheduled_automations

        result = scheduled_automations.run_due(db)
        deliver_pending(db)
        ran = f"; automations ran {result.checked}"
    return f"{report.status if report else 'taken'}{ran}"
