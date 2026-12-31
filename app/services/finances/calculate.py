"""The calculations an automation can read on the newest monthly report: the report's
lines mapped to the adopted budget, year to date; cash, reconciliations and runway;
payments matched to the board's approvals; reserves and arrears totals; and what the
code found worth raising. Worked out once a month and kept, so every automation that
reads them, and every run, sees the same figures.

Numbers come from code (checks.py). The model only reads the adopted budget into lines
and says which report line belongs to which (assistant.py), and code checks that too.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import (
    Document,
    DocumentAccess,
    DocumentChunk,
    FinanceReview,
    InboundEmail,
    as_utc,
)
from app.services import account_maps, reading_guides
from app.services.finances import assistant, checks, reports

log = logging.getLogger(__name__)

APPROVAL_DAYS = 200
# Raise when the calculations change, so a month already worked out is worked out again
# (its next run reads the new figures; a run already sent isn't sent again by this).
CALC_VERSION = 13


knobs = reports.knobs  # one place reads the review's settings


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
    """The adopted budget's lines for the year, mapped to the report's lines. A reading
    that comes back with no lines is tried once more; if it's still empty the budget is
    returned marked unread, so the review says it couldn't compare rather than that there
    is no budget."""
    if not latest.get("lines"):
        return None, 0
    guided = reading_guides.budget_for(db, year)
    if guided is not None:
        return _map_to_guide(db, latest, guided, model)
    found = adopted_budget(db)
    if found is None:
        return None, 0
    title, text = found
    cost = 0
    for attempt in (1, 2):
        reply = model.ask(
            model=reports._model_name(),
            system=assistant.BUDGET_PROMPT.format(year=year),
            prompt=assistant.budget_prompt(text, title, latest["lines"]),
            schema=assistant.budget_schema(),
            max_tokens=16_000,
            reading=True,
        )
        cost += reports._record(db, reply, reports._model_name())
        data = reply.data if isinstance(reply.data, dict) else {}
        budget = assistant.clean_budget(data, text, year, latest["lines"])
        log.info(
            "budget map %s: column %r, %d of %d lines kept, %d report lines mapped, totals %s",
            attempt,
            budget.get("column", ""),
            len(budget["lines"]),
            len(data.get("lines") or []),
            sum(1 for v in budget["map"].values() if v),
            sorted(budget.get("totals", {})),
        )
        if budget["lines"]:
            budget["title"], budget["source"] = title, "document"
            return budget, cost
    return {"year": year, "title": title, "lines": [], "map": {}, "unread": True}, cost


def _map_to_guide(db: Session, latest: dict, guided: dict, model) -> tuple[dict, int]:
    """The confirmed budget's lines, as the board confirmed them, with the manager's
    report lines matched to them. Only the matching is the model's: it reads the
    confirmed lines, never the budget document."""
    confirmed_map = account_maps.confirmed(db)
    if confirmed_map is not None:
        names = {ln["name"] for ln in guided["lines"]}
        mapping, new = account_maps.mapping_for(confirmed_map, latest["lines"], names)
        log.info(
            "budget map: confirmed guide %s and account map %s, %d report lines new",
            guided["guide_id"],
            confirmed_map.id,
            len(new),
        )
        return {**guided, "map": mapping, "account_map": confirmed_map.id, "new_lines": new}, 0
    text = reading_guides.as_text(guided)
    year = guided["year"]
    reply = model.ask(
        model=reports._model_name(),
        system=assistant.BUDGET_PROMPT.format(year=year),
        prompt=assistant.budget_prompt(text, guided["title"], latest["lines"]),
        schema=assistant.budget_schema(),
        max_tokens=16_000,
        reading=True,
    )
    cost = reports._record(db, reply, reports._model_name())
    data = reply.data if isinstance(reply.data, dict) else {}
    names = {ln["name"] for ln in guided["lines"]}
    known = {ln["name"] for ln in latest["lines"]}
    mapping = {}
    for pair in data.get("map") or []:
        r, b = str(pair.get("report_line") or ""), str(pair.get("budget_line") or "")
        if r in known:
            mapping[r] = b if b in names else ""
    log.info(
        "budget map: confirmed guide %s, %d lines, %d report lines mapped",
        guided["guide_id"],
        len(guided["lines"]),
        sum(1 for v in mapping.values() if v),
    )
    return {**guided, "map": mapping}, cost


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


_REPLY_TAIL = re.compile(
    r"^(?:On [^\n]{5,300}(?:\n[^\n]{0,200})?wrote:\s*$|-{2,}\s*Original Message\s*-{2,})",
    re.MULTILINE | re.IGNORECASE,
)
_MSG_DATE = re.compile(
    r"^(?:Date|Sent):\s*(?:\w+,\s*)?(\d{4}-\d{2}-\d{2}|\w+ \d{1,2},? \d{4})", re.MULTILINE
)


def own_words(text: str) -> str:
    """A message's own words: quoted lines and the replied-to message under "On ... wrote:"
    cut. A forwarded message stays: it's what's being passed on, often the approval ask."""
    text = "\n".join(line for line in text.split("\n") if not line.lstrip().startswith(">"))
    found = _REPLY_TAIL.search(text)
    return text[: found.start()] if found else text


def _parse_date(text: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def messages_in(text: str, first: date | None) -> list[tuple[date | None, str]]:
    """The messages in an email's text or an exported mail archive, each with its own
    date from its "Date:" header. What comes before the first header is dated `first`
    (the email's own date), or left out when that's unknown."""
    heads = list(_MSG_DATE.finditer(text))
    out = [(first, text[: heads[0].start()] if heads else text)]
    for i, h in enumerate(heads):
        stop = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        out.append((_parse_date(h.group(1)), text[h.start() : stop]))
    return [(d, own_words(t)) for d, t in out if d is not None and t.strip()]


def find_approvals(db: Session, threshold: int) -> list[dict]:
    """Approvals the board's email shows: kept emails, and the board's email documents
    (threads, and mail archives sent in as attachments), read message by message with
    quoted replies cut. Never other documents, whose tables (a budget's "approved" column)
    aren't approvals. Only dates and amounts come out of it: never who wrote or what else
    it said."""
    since = utcnow() - timedelta(days=APPROVAL_DAYS)
    floor = since.date()
    found: list[dict] = []

    def add(text: str, when: date | None) -> None:
        for d, words in messages_in(text, when):
            if d >= floor:
                found.extend(approvals_in(words, d, threshold))

    for e in db.scalars(
        select(InboundEmail).where(
            InboundEmail.received_at >= since, InboundEmail.body.ilike("%approv%")
        )
    ):
        add(f"{e.subject}\n{e.body}", as_utc(e.sent_at or e.received_at).date())
    board = select(DocumentAccess.document_id).where(DocumentAccess.role == "board")
    for (text,) in db.execute(
        select(DocumentChunk.text)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(
            Document.deleted_at.is_(None),
            Document.source == "email",
            Document.id.in_(board),
            DocumentChunk.text.ilike("%approv%"),
        )
        .limit(2000)
    ):
        add(text, None)
    return one_per_bill(found)


def watched_units(db: Session) -> frozenset[str]:
    """The units the board already knows about: those whose arrears finding carries the
    board's own words (context an editor added, or a note on an "explained" rejection)."""
    from app.services import findings as finding_service

    keys = finding_service.notes_by_key(db)
    return frozenset(k[len(checks.UNIT_CHECK) :] for k in keys if k.startswith(checks.UNIT_CHECK))


def for_latest(db: Session, *, model=None) -> FinanceReview | None:
    """The newest month's figures and findings: worked out the first time anything asks,
    then kept. None while a report is still being read, or with none read yet."""
    report = reports.latest(db)
    if report is None:
        return None
    done = db.scalar(select(FinanceReview).where(FinanceReview.period_end == report.period_end))
    held = reports.statements(db)
    reports_held = [f"{r.period_end.isoformat()}:{r.id}" for r, _ in held]
    k = knobs()
    end = report.period_end
    year = checks.fiscal_year_start(end, k.fiscal_start).year
    if k.fiscal_start != 1 and end.month >= k.fiscal_start:
        year += 1  # a fiscal year is named for the year it ends in
    guide = reading_guides.confirmed_for(db, year)
    guide_id = guide.id if guide is not None else None
    confirmed_map = account_maps.confirmed(db) if guide is not None else None
    map_id = confirmed_map.id if confirmed_map is not None else None
    watched = watched_units(db)
    if (
        done is not None
        and (done.figures or {}).get("version") == CALC_VERSION
        and (done.figures or {}).get("reports_held") == reports_held
        and (done.figures or {}).get("budget_guide") == guide_id  # a newly confirmed guide
        and (done.figures or {}).get("account_map") == map_id
        and (done.figures or {}).get("watched", []) == sorted(watched)  # the board spoke
        and not (done.figures or {}).get("budget_unread")  # an empty reading is tried again
    ):
        return done  # worked out on the same reports with the same calculations
    model = model or reports._model()
    if model is None:
        return done
    latest = held[-1][1]
    budget, cost = map_budget(db, latest, year, model)
    figures, flags = checks.review(
        reports.with_units(db, held), budget, find_approvals(db, k.threshold), k, watched
    )
    figures["budget_title"] = (budget or {}).get("title", "")
    figures["threshold"] = k.threshold
    figures["flags"] = flags
    figures["version"] = CALC_VERSION
    figures["budget_guide"] = guide_id
    figures["account_map"] = map_id
    figures["watched"] = sorted(watched)
    figures["reports_held"] = reports_held  # a month that arrives late is worked in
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


# --- Explanations -----------------------------------------------------------------------

ARREARS_TERMS = ["payment plan", "arrears", "delinquent", "collections", "past due", "lien"]


def _payees_for(statements: list[dict], names: list[str]) -> list[str]:
    """The payees most paid, this year, under a report category that matches one of the
    lines named: who the money on that line went to."""
    want = [n.lower() for n in names if n]
    totals: dict[str, float] = {}
    for s in statements:
        for p in s.get("payments", []):
            cat = (p.get("category") or "").lower()
            if cat and any(w in cat or cat in w for w in want):
                totals[p["payee"]] = totals.get(p["payee"], 0) + (p.get("amount") or 0)
    return [k for k, _ in sorted(totals.items(), key=lambda x: -x[1])[:3]]


def finding_terms(flag: dict, figures: dict, statements: list[dict]) -> list[str]:
    """What to search for to explain one finding: its line, the payees behind it, and the
    amounts it names; for arrears, the words collections are spoken of in."""
    fid = flag["id"]
    amounts = re.findall(r"\$[\d,]+(?:\.\d{2})?", f"{flag['title']} {flag.get('detail', '')}")
    if fid == "arrears":
        return ARREARS_TERMS
    for prefix in ("over-", "ahead-", "behind-", "unbudgeted-"):
        if fid.startswith(prefix):
            name = fid[len(prefix) :]
            row = next((r for r in figures.get("budget_lines", []) if r["name"] == name), {})
            lines = [name, *row.get("from", [])]
            return [*lines, *_payees_for(statements, lines), *amounts[:2]]
    if fid == "approvals":
        payees = [p["payee"] for p in figures.get("payments_over", []) if not p["approval"]]
        return [*payees[:4], "approve", *amounts[:2]]
    for prefix in ("dup-", "missing-"):
        if fid.startswith(prefix):
            return [fid[len(prefix) :].rsplit("-", 1)[0], *amounts[:2]]
    if fid.startswith("reserve-"):
        return ["reserve contribution", "reserve transfer", "reserves", *amounts[:2]]
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z&'-]{3,}", flag["title"])]
    return [*words[:6], *amounts[:2]]


def _board_notes(db: Session, flags: list[dict]) -> dict[str, list]:
    """What the board said about findings with these flags' keys (a rejection's "already
    explained" note still in force, or context an editor added), as passages by flag id."""
    from app.services import explanations as explain
    from app.services import findings as finding_service

    by_key = finding_service.notes_by_key(db)
    out: dict[str, list] = {}
    for f in flags:
        for n in by_key.get(finding_service.key_of(f["id"]), []):
            title = f"The board's note on {n.source}"
            out.setdefault(f["id"], []).append(explain.Passage("", title, n.said_on, n.text))
    return out


def explanations(db: Session, review: FinanceReview, *, model=None) -> dict[str, dict]:
    """The month's findings that need the treasurer or are questions for management,
    each searched for an explanation in what the board may read (explanations.py). Worked
    out the first time an automation that reads them asks, then kept with the figures."""
    from app.permissions import Role
    from app.services import explanations as explain

    figures = review.figures or {}
    notes = _board_notes(db, figures.get("flags", []))
    heard = sorted(f"{fid}:{p.title}:{p.text}" for fid, ps in notes.items() for p in ps)
    fingerprint = hashlib.sha256("\n".join(heard).encode()).hexdigest()[:16] if heard else ""
    kept = figures.get("explanations")
    if (
        isinstance(kept, dict)
        and kept.get("version") == CALC_VERSION
        and kept.get("notes", "") == fingerprint
    ):
        return kept.get("found", {})
    model = model or reports._model()
    if model is None:
        return {}
    held = [s for _, s in reports.statements(db)]
    # A unit's arrears are the board's to explain, never searched for in its email.
    flags = [
        f
        for f in figures.get("flags", [])
        if f["level"] in ("now", "ask") and not f["id"].startswith(checks.UNIT_CHECK)
    ]
    findings = [
        explain.Finding(f["id"], f["title"], f.get("detail", ""), finding_terms(f, figures, held))
        for f in flags
    ]
    try:
        found, reply = explain.explain(
            db, Role.BOARD, findings, model, reports._model_name(), now=utcnow(), notes=notes
        )
    except Exception:  # noqa: BLE001 - no explanations this time; tried again next run
        log.exception("finding explanations failed")
        return {}
    cost = reports._record(db, reply, reports._model_name()) if reply is not None else 0
    review.figures = {
        **figures,
        "explanations": {"version": CALC_VERSION, "found": found, "notes": fingerprint},
    }
    review.cost_micros = (review.cost_micros or 0) + cost
    db.commit()
    return found
