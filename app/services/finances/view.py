"""The review as the email shows it: every figure already written as text, so the
templates only lay it out."""

from __future__ import annotations

from app.services.finances.checks import money

LEVELS = {"now": "Needs you", "ask": "Ask management", "info": "For your information"}
KIND_NAMES = {
    "operating": "Operating",
    "reserve": "Reserve",
    "petty_cash": "Petty cash",
    "other": "Other",
}


def _pct(a: float | None, b: float | None) -> str:
    if not a or not b:
        return ""
    return f"{round(a / b * 100)}%"


def build(figures: dict, take: dict) -> dict:
    why = take.get("why") or {}
    flags = figures.get("flags") or []
    groups = []
    for level in ("now", "ask", "info"):
        items = [
            {"title": f["title"], "detail": f.get("detail", ""), "why": why.get(f["id"], "")}
            for f in flags
            if f["level"] == level
        ]
        if items:
            groups.append({"label": LEVELS[level], "level": level, "entries": items})
    cash = [
        {
            "name": c["name"],
            "kind": KIND_NAMES.get(c["kind"], c["kind"]),
            "book": money(c["book"]),
            "bank": money(c["bank"]) if c.get("bank") is not None else "no statement",
            "lowest": (
                money(c["lowest"]) + (f" ({c['lowest_date']})" if c.get("lowest_date") else "")
            )
            if c.get("lowest") is not None
            else "",
            "reconciled": "yes" if c["reconciled"] else "no",
        }
        for c in figures.get("cash", [])
    ]
    lines = []
    for r in figures.get("budget_lines", []):
        if r["status"] == "ok" and abs(r["variance"]) < 1 and not r["ytd_actual"]:
            continue
        lines.append(
            {
                "name": r["name"],
                "kind": r["kind"],
                "annual": money(r["annual"]),
                "ytd": money(r["ytd_actual"]),
                "expected": money(r["expected"]),
                "variance": money(r["variance"]),
                "used": f"{r['used']}%" if r.get("used") is not None else "",
                "status": {
                    "over": "over budget",
                    "ahead": "ahead of pace",
                    "behind": "behind pace",
                    "unbudgeted": "no budget",
                    "ok": "",
                }[r["status"]],
            }
        )
    order = {"over budget": 0, "ahead of pace": 1, "behind pace": 2, "no budget": 3, "": 4}
    lines.sort(key=lambda x: order[x["status"]])
    glance = []
    if figures.get("operating_book") is not None:
        glance.append(("Operating cash (books)", money(figures["operating_book"])))
    glance.append(("Reserves (books)", money(figures.get("reserve_book"))))
    if figures.get("runway_months") is not None:
        glance.append(
            ("Operating cash covers", f"about {figures['runway_months']} months of spending")
        )
    for kind, label in (("income", "Income"), ("expense", "Spending")):
        k = figures.get(kind)
        if k:
            glance.append(
                (
                    f"{label} so far this year",
                    f"{money(k['ytd_actual'])} against {money(k['expected'])} expected by now "
                    f"({money(k['annual'])} for the year)",
                )
            )
    r = figures.get("receivables") or {}
    if r.get("balance") is not None:
        text = f"{money(r['balance'])} owed in all, {money(r.get('over_90'))} of it over 90 days"
        glance.append(("Arrears (totals only)", text))
    if figures.get("reserve_transfer_month") is not None:
        planned = figures.get("reserve_contribution_monthly")
        glance.append(
            (
                "Moved to reserves this month",
                money(figures["reserve_transfer_month"])
                + (f" (budget plans {money(planned)} a month)" if planned else ""),
            )
        )
    payments = [
        {
            "date": p.get("date", ""),
            "payee": p["payee"],
            "amount": money(p["amount"]),
            "approval": f"approved {p['approval']}" if p["approval"] else "no approval found",
        }
        for p in figures.get("payments_over", [])
    ]
    owed = [
        {"date": a["date"], "amount": money(a["amount"])}
        for a in figures.get("approved_not_paid", [])
    ]
    gaps = []
    for g in figures.get("inferred_gaps", []):
        gaps.append(
            f"Between the {g['after']} and {g['before']} reports, "
            f"{g['months']} month(s) are missing; "
            f"from the year-to-date figures they had income of {money(g.get('income'))} "
            f"and spending of {money(g.get('expense'))}."
        )
    return {
        "month": figures.get("month", ""),
        "headline": take.get("headline", ""),
        "take": take.get("take", ""),
        "groups": groups,
        "glance": glance,
        "cash": cash,
        "lines": lines,
        "payments": payments,
        "payments_total": money(figures.get("payments_total")),
        "threshold": money(get_threshold(figures)),
        "owed": owed,
        "questions": take.get("questions") or [],
        "gaps": gaps,
        "budget_title": figures.get("budget_title", ""),
        "books_start": figures.get("books_start", ""),
        "months_covered": figures.get("months_covered"),
        "reports": len(figures.get("reports_this_year", [])),
    }


def get_threshold(figures: dict) -> float:
    from app.config import get_settings

    return float(get_settings().finance_review_threshold)
