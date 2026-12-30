"""What an automation reads of the monthly financial report: the report itself, as read,
and the calculations on it (calculate.py), each as text the assistant cites and, for a
calculation, a table the email shows as worked out.

Board only: these read the board's approvals and the board's view of the money, so an
automation that reaches management reads none of them (automation_reads.read).
No owner's name is in any of them: owner pages were cut before the report was read.
Arrears are totals by age, except in UNITS, which an automation reads only when it's
asked for: each unit that matters this month by its number and balance, read off the
owner pages by code (pdfs.unit_rows), never with a name.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.services.finances import calculate, reports
from app.services.finances.checks import money

REPORT = "financial_report"
BUDGET = "budget_check"
CASH = "cash_check"
PAYMENTS = "payments_check"
RESERVES = "reserves_check"
UNITS = "arrears_by_unit"
EXPLAIN = "finding_explanations"

# key: what it reads, in plain words for the card
READS: dict[str, str] = {
    REPORT: "the newest monthly financial report management sent the board (owners' names "
    "and units cut out)",
    BUDGET: "that report's income and spending against the adopted budget, line by line, "
    "year to date (worked out by the portal)",
    CASH: "cash in each account, the bank reconciliations and how many months of spending "
    "operating cash covers after approved bills (worked out by the portal)",
    PAYMENTS: "payments over the approval threshold matched to approvals in the board's "
    "email, and approved bills with no payment in the reports yet (worked out by the portal)",
    RESERVES: "money moved to and from reserves against the budget, and arrears as totals "
    "by age (worked out by the portal)",
    UNITS: "arrears unit by unit, with no owner's name: the units the board already knows "
    "about and how each moved since the last report, and any other unit that fell further "
    "behind (worked out by the portal; for readers who also get management's report)",
    EXPLAIN: "an explanation for each finding, looked for in the board's email, minutes and "
    "documents from the last four months (owners' names and units cut out)",
}
CALCULATED = (BUDGET, CASH, PAYMENTS, RESERVES, UNITS)

LEVELS = {"now": "needs the treasurer now", "ask": "a question for management", "info": "FYI"}
KIND_NAMES = {"operating": "Operating", "reserve": "Reserve", "petty_cash": "Petty cash"}

# Which read each finding belongs to, by the start of its id (checks.review).
_FLAG_READS = (
    (CASH, ("rec-", "norec", "neg-", "fees-", "runway", "bank-", "deposits-")),
    (
        BUDGET,
        (
            "over-",
            "ahead-",
            "behind-",
            "unbudgeted-",
            "unmapped",
            "their-budget",
            "budget-read",
            "budget-guide",
            "account-map",
        ),
    ),
    (PAYMENTS, ("approvals", "dup-", "missing-")),
    (UNITS, ("unit-", "units-")),
    (RESERVES, ("reserve-", "arrears", "stuck-", "transfer-")),
    (REPORT, ("missing", "adds-up", "note-")),
)


@dataclass
class Read:
    key: str  # one of READS
    title: str
    text: str
    table: dict | None = None  # {"title", "headers", "rows"}, for the email
    calculated: bool = False
    findings: list[dict] = field(default_factory=list)


def _flags_for(key: str, flags: list[dict]) -> list[dict]:
    out = []
    for f in flags:
        owner = next(
            (k for k, starts in _FLAG_READS if any(f["id"].startswith(s) for s in starts)), REPORT
        )
        if owner == key:
            out.append(f)
    return out


def with_explanations(flags: list[dict], found: dict[str, dict]) -> list[dict]:
    """The findings as they read once explained: an explained one is FYI, with what
    explains it and where that's said; a partly explained one keeps its level."""
    out = []
    for f in flags:
        e = found.get(f["id"])
        if e is None:
            out.append(f)
            continue
        g = {**f, "explanation": e}
        if e["status"] == "explained":
            g["level"] = "info"
        out.append(g)
    order = {"now": 0, "ask": 1, "info": 2}
    return sorted(out, key=lambda x: order[x["level"]])


def with_settled(flags: list[dict], settled: dict[str, str]) -> list[dict]:
    """The findings as they read once the board's earlier rejections are counted: one it
    rejected whose rejection still holds (findings.settled) is FYI, with the board's
    reason, so it isn't raised again."""
    out = [
        {**f, "level": "info", "settled": settled[f["id"]]} if f["id"] in settled else f
        for f in flags
    ]
    order = {"now": 0, "ask": 1, "info": 2}
    return sorted(out, key=lambda x: order[x["level"]])


def _findings_text(flags: list[dict]) -> str:
    if not flags:
        return "Findings: none."
    lines = []
    for f in flags:
        e = f.get("explanation")
        if f.get("settled"):
            lines.append(
                f"- ({LEVELS['info']}) {f['title']}. The board settled this earlier "
                f"({f['settled']}). Don't raise it."
            )
        elif e and e["status"] == "explained":
            lines.append(
                f"- ({LEVELS['info']}) {f['title']}. Explained: {e['reason']} ({e['source']}). "
                "Nothing to raise unless asked."
            )
        else:
            line = f"- ({LEVELS[f['level']]}) {f['title']}. {f.get('detail', '')}".strip()
            if e:
                line += f" Partly explained: {e['reason']} ({e['source']})."
            lines.append(line)
    return "Findings:\n" + "\n".join(lines)


def _report(statement: dict, figures: dict, flags: list[dict]) -> Read:
    lines = [
        f"Management's report for {figures.get('month', '')}, "
        f"from {statement.get('manager') or 'the manager'}."
    ]
    lines.append(
        f"The manager's books start {figures.get('books_start', '')}; this year's reports: "
        f"{len(figures.get('reports_this_year', []))}; missing months: "
        f"{', '.join(figures.get('missing_months', [])) or 'none'}."
    )
    t = statement.get("totals") or {}
    lines.append(
        f"Income {money(t.get('income_month'))} this month, {money(t.get('income_ytd'))} year to "
        f"date; spending {money(t.get('expense_month'))} this month, "
        f"{money(t.get('expense_ytd'))} year to date (as the report prints them)."
    )
    lines.append("Report lines (month actual / year to date / the report's own annual budget):")
    for ln in statement.get("lines", []):
        lines.append(
            f"- {ln['kind']}: {ln['name']}: {money(ln.get('month_actual'))} / "
            f"{money(ln.get('ytd_actual'))} / {money(ln.get('annual_budget'))}"
        )
    pays = statement.get("payments", [])
    lines.append(
        f"Payments this month: {len(pays)}, {money(figures.get('payments_total'))} in all."
    )
    for p in pays[:60]:
        lines.append(
            f"- {p.get('date', '')} {p.get('payee', '')} {money(p.get('amount'))} "
            f"{p.get('memo', '')}".rstrip()
        )
    for n in statement.get("notes", [])[:10]:
        lines.append(f"Note: {n}")
    lines.append(_findings_text(flags))
    return Read(
        REPORT,
        f"Monthly financial report, {figures.get('month', '')}",
        "\n".join(lines),
        findings=flags,
    )


def _budget(figures: dict, flags: list[dict]) -> Read:
    title = figures.get("budget_title") or ""
    if not figures.get("budget_lines"):
        text = (
            f"The portal couldn't read the adopted budget ({title}) this month, so nothing "
            "was compared against it. Say so, and that running the review again tries once more."
            if figures.get("budget_unread")
            else "No adopted budget was found among the board's documents, so nothing was compared."
        )
        return Read(
            BUDGET,
            "Against the adopted budget",
            text + "\n" + _findings_text(flags),
            calculated=True,
            findings=flags,
        )
    read = (
        "as the board confirmed it in its reading guide"
        if figures.get("budget_source") == "guide"
        else "read from the budget document; the board hasn't confirmed a reading guide yet"
    )
    head = [
        f"Against the adopted budget ({title}, {read}), for the "
        f"{figures.get('months_covered')} months the manager's books cover this year."
    ]
    if figures.get("account_map"):
        head.append(
            "Each budget line is compared with the manager's report lines the board's "
            'confirmed account map files under it, named after "from" below. The manager\'s '
            "report may print its own budget for a line, or none: where it differs from "
            "this comparison, go by this comparison and the board's filing, not the report."
        )
    for kind, label in (("income", "Income"), ("expense", "Spending")):
        k = figures.get(kind)
        if k:
            head.append(
                f"{label}: {money(k['ytd_actual'])} so far against {money(k['expected'])} "
                f"expected by now, {money(k['annual'])} for the year."
            )
    rows = []
    status = {
        "over": "over budget",
        "ahead": "ahead of pace",
        "behind": "behind pace",
        "unbudgeted": "no budget",
        "ok": "",
    }
    for r in figures["budget_lines"]:
        if r["status"] == "ok" and not r["ytd_actual"]:
            continue
        rows.append(
            [
                r["name"],
                money(r["annual"]),
                money(r["ytd_actual"]),
                money(r["expected"]),
                f"{r['used']}%" if r.get("used") is not None else "",
                status[r["status"]],
            ]
        )
        src = r.get("from") or []
        head.append(
            f"- {r['kind']}: {r['name']}: {money(r['ytd_actual'])} of {money(r['annual'])}, "
            f"{money(r['expected'])} expected by now; {status[r['status']] or 'on pace'}"
            + (f"; from {', '.join(src)}." if src else ".")
        )
    order = {"over budget": 0, "ahead of pace": 1, "behind pace": 2, "no budget": 3, "": 4}
    rows.sort(key=lambda x: order[x[5]])
    for u in figures.get("unmapped", [])[:10]:
        head.append(f"- Not in the adopted budget: {u['name']} {money(u['ytd_actual'])} so far.")
    outside = figures.get("outside_by_map") or []
    if outside:
        head.append(
            "The board's account map says the budget has no line for these report lines, "
            "so they aren't compared with it: "
            + "; ".join(f"{o['name']} {money(o['ytd_actual'])}" for o in outside[:10])
            + "."
        )
    head.append(_findings_text(flags))
    table = {
        "title": "Against the adopted budget, year to date",
        "headers": ["Line", "Budget for the year", "So far", "Expected by now", "Used", ""],
        "rows": rows,
    }
    return Read(BUDGET, "Against the adopted budget", "\n".join(head), table, True, flags)


def _cash(figures: dict, flags: list[dict]) -> Read:
    lines, rows = [], []
    for c in figures.get("cash", []):
        bank = money(c["bank"]) if c.get("bank") is not None else "no bank statement"
        low = (
            money(c["lowest"]) + (f" on {c['lowest_date']}" if c.get("lowest_date") else "")
            if c.get("lowest") is not None
            else ""
        )
        rec = "reconciled" if c["reconciled"] else "not reconciled"
        kind = KIND_NAMES.get(c["kind"], "Other")
        lines.append(
            f"- {c['name']} ({kind}): books {money(c['book'])}, bank {bank}, {rec}"
            + (f", lowest {low}" if low else "")
            + "."
        )
        rows.append([c["name"], money(c["book"]), bank, low, "yes" if c["reconciled"] else "no"])
    if figures.get("operating_after_approved") is not None:
        avg, avg_in = figures.get("average_month_spending"), figures.get("average_month_income")
        text = (
            f"Operating cash on the books {money(figures.get('operating_book'))}, less "
            f"{money(figures.get('approved_not_paid_total') or 0)} approved with no payment in "
            f"the reports through {figures.get('month')}, leaves "
            f"{money(figures['operating_after_approved'])}. An average month spends "
            f"{money(avg)}" + (f" and brings in {money(avg_in)}" if avg_in else "")
        )
        if figures.get("runway_months") is not None:
            text += (
                f", so at this pace operating cash lasts about {figures['runway_months']} months."
            )
        else:
            text += (
                ", so income covers spending on average; cash after approved bills is about "
                f"{figures.get('cushion_months')} months of spending."
            )
        lines.append(text)
    cross = figures.get("bank_against_books") or {}
    if cross.get("unrecorded"):
        why = (
            ""
            if cross.get("month_before_held", True)
            else f" (the {cross.get('month_before')} report is missing, so checks written "
            "then can't be matched)"
        )
        lines.append(f"Cleared the operating account with no register entry{why}:")
        for i in cross["unrecorded"][:10]:
            lines.append(
                f"- {i.get('date', '')} {money(i['amount'])}"
                + (f", check {i['check_number']}" if i.get("check_number") else "")
                + "."
            )
    lines.append(_findings_text(flags))
    table = {
        "title": "Cash",
        "headers": ["Account", "Books", "Bank", "Lowest", "Reconciled"],
        "rows": rows,
    }
    return Read(CASH, "Cash, reconciliations and runway", "\n".join(lines), table, True, flags)


def _payments(figures: dict, flags: list[dict]) -> Read:
    threshold = money(figures.get("threshold"))
    lines, rows = [f"Payments of {threshold} or more this month, and the approvals found:"], []
    for p in figures.get("payments_over", []):
        appr = f"approved {p['approval']}" if p["approval"] else "no approval found"
        lines.append(f"- {p.get('date', '')} {p['payee']} {money(p['amount'])}: {appr}.")
        rows.append([p.get("date", ""), p["payee"], money(p["amount"]), appr])
    if not figures.get("payments_over"):
        lines.append("- none.")
    owed = figures.get("approved_not_paid", [])
    if owed:
        lines.append(
            "Approved in the board's email, with no payment in the reports through "
            f"{figures.get('month')} (paid since, or still to pay; the next report shows which):"
        )
        for a in owed:
            lines.append(f"- {money(a['amount'])}, approved {a['date']}.")
            rows.append(
                [
                    a["date"],
                    f"(approved; not paid by {figures.get('month')})",
                    money(a["amount"]),
                    "",
                ]
            )
    lines.append(_findings_text(flags))
    table = {
        "title": f"Payments of {threshold} or more",
        "headers": ["Date", "Payee", "Amount", "Approval"],
        "rows": rows,
    }
    return Read(PAYMENTS, "Payments and approvals", "\n".join(lines), table, True, flags)


def _reserves(figures: dict, flags: list[dict]) -> Read:
    lines, rows = [], []
    monthly = figures.get("reserve_contribution_monthly")
    ytd = figures.get("reserve_transfer_ytd")
    held = figures.get("reserve_months_held")
    planned = figures.get("reserve_planned_held")
    text = (
        f"Reserves on the books {money(figures.get('reserve_book'))}. Moved to reserves "
        f"this month {money(figures.get('reserve_transfer_month'))}"
    )
    if ytd is not None:
        text += f"; this year, in the {held} months of reports held, {money(ytd)}"
    if monthly:
        text += (
            f", against {money(planned)} the budget plans for those months "
            f"({money(monthly)} a month)"
        )
    lines.append(text + ".")
    rows.append(["Reserves (books)", money(figures.get("reserve_book"))])
    rows.append(["Moved to reserves this month", money(figures.get("reserve_transfer_month"))])
    if ytd is not None:
        rows.append([f"Moved to reserves this year ({held} months held)", money(ytd)])
    if planned:
        rows.append(["Budget plans for those months", money(planned)])
    r = figures.get("receivables") or {}
    unpaid = r.get("total_unpaid")
    if unpaid is None and r.get("balance") is not None:
        unpaid = round(r["balance"] + abs(r.get("prepayments") or 0), 2)
    if unpaid is not None:
        before = (figures.get("receivables_before") or {}).get("over_90")
        lines.append(
            f"Arrears, totals only: {money(unpaid)} unpaid, {money(r.get('over_90'))} of it over "
            "90 days"
            + (
                f" ({money(before)} over 90 days in the report before)."
                if before is not None
                else "."
            )
            + " The age buckets are in the table."
        )
        rows.append(["Arrears unpaid in all", money(unpaid)])
        for key, label in (
            ("days_0_30", "Under 30 days"),
            ("days_31_60", "31 to 60 days"),
            ("days_61_90", "61 to 90 days"),
            ("over_90", "Over 90 days"),
        ):
            if r.get(key) is not None:
                rows.append([f"Arrears {label.lower()}", money(r[key])])
        if r.get("prepayments"):
            rows.append(["Paid ahead (not netted above)", money(abs(r["prepayments"]))])
    lines.append(_findings_text(flags))
    table = {"title": "Reserves and arrears (totals only)", "headers": ["", ""], "rows": rows}
    return Read(RESERVES, "Reserves and arrears", "\n".join(lines), table, True, flags)


def _units(figures: dict, flags: list[dict]) -> Read:
    rows = figures.get("units") or []
    known = [u for u in rows if u.get("watched")]
    others = [u for u in rows if not u.get("watched")]
    lines = [
        "Arrears unit by unit, read by code off the owner pages of the report: units only, "
        "never owners' names."
    ]
    if known:
        lines.append(
            "Units the board already knows about (the board's words are on their findings): "
            + ", ".join(u["unit"] for u in known)
            + "."
        )
    if others:
        lines.append("Other units raised this month: " + ", ".join(u["unit"] for u in others) + ".")
    if not rows:
        lines.append("No unit needs raising this month.")
    lines.append(_findings_text(flags))
    table = {
        "title": "Arrears by unit",
        "headers": ["Unit", "Owed", "Over 90 days", "Last report"],
        "rows": [
            [
                u["unit"] + ("" if u.get("watched") else " (new)"),
                money(u["owed"]),
                money(u["over_90"]),
                money(u["before"]) if u.get("before") is not None else "",
            ]
            for u in known + others
        ],
    }
    return Read(UNITS, "Arrears by unit", "\n".join(lines), table, True, flags)


def reads(db: Session, keys: list[str], *, model=None) -> list[Read]:
    """What the automation reads of the newest report, for the keys it names. Nothing
    while a report is still being read, or none has been."""
    wanted = [k for k in READS if k in keys and k != EXPLAIN]
    if not wanted:
        return []
    review = calculate.for_latest(db, model=model)
    if review is None:
        return []
    report = reports.latest(db)
    statement = report.statement if report is not None else {}
    figures = review.figures
    flags = figures.get("flags", [])
    if EXPLAIN in keys:
        flags = with_explanations(flags, calculate.explanations(db, review, model=model))
        figures = review.figures
    from app.services import findings as finding_service

    flags = with_settled(flags, finding_service.settled(db, flags))
    build = {
        REPORT: lambda f: _report(statement, figures, f),
        BUDGET: lambda f: _budget(figures, f),
        CASH: lambda f: _cash(figures, f),
        PAYMENTS: lambda f: _payments(figures, f),
        RESERVES: lambda f: _reserves(figures, f),
        UNITS: lambda f: _units(figures, f),
    }
    return [build[k](_flags_for(k, flags)) for k in wanted]
