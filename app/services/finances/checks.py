"""The monthly finance review's arithmetic and judgment rules, as plain functions over
the statements read from each month's report and the adopted budget. No database, no
model: everything here is worked out by code, so the email never states a figure the
reports and the budget don't support.

Inputs:

- statements: what extract.clean returned for each month's report, oldest first.
- budget: {"year", "lines": [{name, section, kind, annual, found}], "map": {report line:
  budget line}} from budget.py, or None when no adopted budget was found.
- approvals: [{date, amount}] that the board's email shows were approved.
- knobs: the community's settings for the review.

Output: (figures, flags). A flag is {id, level, title, detail}; level is "now" (needs the
treasurer), "ask" (a question for management) or "info".
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]
CENT = 0.01


@dataclass(frozen=True)
class Knobs:
    threshold: int = 2500
    over_percent: int = 10
    over_floor: int = 1000
    fiscal_start: int = 1
    budget_level: str = "info"  # a line over, ahead of or behind the year's projection
    unit_floor: int = 100  # a unit this much further behind than last report is raised


def money(v: float | None) -> str:
    if v is None:
        return "not given"
    sign = "-" if v < 0 else ""
    return f"{sign}${abs(v):,.2f}"


def month_label(d: date) -> str:
    return f"{MONTHS[d.month - 1]} {d.year}"


def _d(s: str | None) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


def fiscal_year_start(d: date, start_month: int) -> date:
    year = d.year if d.month >= start_month else d.year - 1
    return date(year, start_month, 1)


def months_between(a: date, b: date) -> int:
    """Months from a's month to b's month, both counted."""
    return (b.year - a.year) * 12 + b.month - a.month + 1


def _close(a: float | None, b: float | None, tol: float = 1.0) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol


# Words that say what kind of account it is, not which one: a reconciliation or a bank
# statement names its account in the bank's words ("HUNTERS RUN HOA - OPERATING"), the
# books in their own ("1050-0000 - CASH OPERATING"), so only the other words can match.
_GENERIC = {"cash", "bank", "checking", "account", "acct", "the", "and", "hoa", "fund"}


def _words(name: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", name.lower()) if w not in _GENERIC}


def _same_account(book_name: str, bank_name: str) -> bool:
    """Whether a statement or reconciliation names this account of the books: a word
    they share beyond the generic ones."""
    return bool(_words(book_name) & _words(bank_name))


# What a finding is about, by the kind of check that raised it: the budget lines a
# budget finding compares (a group's lines one by one), or the account a cash finding
# names. A board note follows these when the checks change how they name the finding.
_BUDGET_CHECKS = ("over-", "ahead-", "behind-", "unbudgeted-")
_ACCOUNT_CHECKS = ("rec-", "neg-", "fees-", "stuck-")
UNIT_CHECK = "unit-"  # one unit's arrears (unit_arrears)


def subjects_for(fid: str) -> list[str]:
    for prefix in _BUDGET_CHECKS:
        if fid.startswith(prefix):
            names = fid[len(prefix) :].split(" + ")
            return [f"budget:{n.strip()}" for n in names if n.strip()]
    for prefix in _ACCOUNT_CHECKS:
        if fid.startswith(prefix):
            return [f"account:{fid[len(prefix) :].strip()}"]
    if fid.startswith(UNIT_CHECK):
        return [f"unit:{fid[len(UNIT_CHECK) :].strip()}"]
    return []


def _flag(flags: list, fid: str, level: str, title: str, detail: str = "") -> None:
    flag = {"id": fid, "level": level, "title": title, "detail": detail}
    subjects = subjects_for(fid)
    if subjects:
        flag["subjects"] = subjects
    flags.append(flag)


# --- Each check -------------------------------------------------------------------------


def books_start(year_statements: list[dict], fy_start: date) -> date:
    """The first month the manager's books cover this year: the fiscal year's start,
    unless the earliest report's year-to-date equals its month (the books began then,
    as when a new manager takes over mid-year)."""
    if not year_statements:
        return fy_start
    first = year_statements[0]
    end = _d(first["period_end"])
    t = first.get("totals") or {}
    if (
        end
        and end.month != fy_start.month
        and _close(t.get("income_month"), t.get("income_ytd"))
        and (_close(t.get("expense_month"), t.get("expense_ytd")))
    ):
        return date(end.year, end.month, 1)
    return fy_start


def adds_up(statement: dict) -> list[str]:
    """Where the report's lines don't add up to its own totals (a misreading or a
    report error); empty when they do or when there's nothing to add."""
    problems = []
    t = statement.get("totals") or {}
    for kind in ("income", "expense"):
        for span in ("month", "ytd"):
            total = t.get(f"{kind}_{span}")
            vals = [
                ln.get(f"{span}_actual") for ln in statement.get("lines", []) if ln["kind"] == kind
            ]
            vals = [v for v in vals if v is not None]
            if total is None or not vals:
                continue
            if abs(sum(vals) - total) > 1.0:
                problems.append(f"{kind} {'this month' if span == 'month' else 'year to date'}")
    return problems


def missing_months(year_statements: list[dict], start: date, end: date) -> list[date]:
    have = {(_d(s["period_end"]).year, _d(s["period_end"]).month) for s in year_statements}
    out, d = [], start
    while d <= end:
        if (d.year, d.month) not in have:
            out.append(d)
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return out


def inferred_gaps(year_statements: list[dict]) -> list[dict]:
    """For a month missing between two reports, its income and spending worked out from
    the year-to-date figures: the later report's year to date, less the earlier one's, less
    the later month's own."""
    out = []
    for prev, cur in zip(year_statements, year_statements[1:], strict=False):
        a, b = _d(prev["period_end"]), _d(cur["period_end"])
        gap = months_between(a, b) - 2
        if gap <= 0:
            continue
        pt, ct = prev.get("totals") or {}, cur.get("totals") or {}
        row = {"months": gap, "after": prev["period_end"], "before": cur["period_end"]}
        for kind in ("income", "expense"):
            y1, y0, m = ct.get(f"{kind}_ytd"), pt.get(f"{kind}_ytd"), ct.get(f"{kind}_month")
            row[kind] = round(y1 - y0 - m, 2) if None not in (y1, y0, m) else None
        out.append(row)
    return out


def budget_lines(latest: dict, budget: dict | None, months: int, knobs: Knobs) -> tuple[list, list]:
    """Each adopted budget line with its year-to-date actual (the sum of the report lines
    mapped to it), the pace for the months the books cover, and how far off it is; and
    the report lines mapped to no budget line."""
    if not budget:
        return [], []
    mapping = budget.get("map") or {}
    group = budget_groups(mapping)
    actual: dict[str, float] = defaultdict(float)
    sources: dict[str, list] = defaultdict(list)
    unmapped = []
    for ln in latest.get("lines", []):
        ytd = ln.get("ytd_actual")
        if ytd is None:
            continue
        targets = _targets(mapping.get(ln["name"]))
        if targets:
            name = group.get(targets[0], targets[0])
            actual[name] += ytd
            sources[name].append(ln["name"])
        elif isinstance(mapping.get(ln["name"]), list):
            continue  # the confirmed account map says the budget has no line for it
        elif abs(ytd) >= 0.5:
            unmapped.append({"name": ln["name"], "kind": ln["kind"], "ytd_actual": round(ytd, 2)})
    rows = []
    for b in _grouped(budget.get("lines", []), group):
        annual = b.get("annual") or 0.0
        ytd = round(actual.get(b["name"], 0.0), 2)
        expected = round(annual * months / 12, 2)
        diff = round(ytd - expected, 2)
        status = "ok"
        if b["kind"] == "income":
            if (
                expected
                and diff < 0
                and -diff >= knobs.over_floor
                and -diff >= expected * knobs.over_percent / 100
            ):
                status = "behind"
        elif annual <= 0:
            status = "unbudgeted" if ytd >= knobs.over_floor else "ok"
        elif ytd > annual + CENT:
            status = "over"
        elif diff >= knobs.over_floor and diff >= expected * knobs.over_percent / 100:
            status = "ahead"
        rows.append(
            {
                "name": b["name"],
                "section": b.get("section", ""),
                "kind": b["kind"],
                "annual": annual,
                "ytd_actual": ytd,
                "expected": expected,
                "variance": diff,
                "used": round(ytd / annual * 100) if annual else None,
                "status": status,
                "from": sources.get(b["name"], []),
                "found": b.get("found", True),
            }
        )
    return rows, unmapped


def outside_by_map(latest: dict, budget: dict | None) -> list[dict]:
    """The report lines with money on them that the board's confirmed account map files
    under no budget line: {name, ytd_actual}."""
    mapping = (budget or {}).get("map") or {}
    out = []
    for ln in latest.get("lines", []):
        ytd = ln.get("ytd_actual")
        if isinstance(mapping.get(ln["name"]), list) and not mapping[ln["name"]] and ytd:
            if abs(ytd) >= 0.5:
                out.append({"name": ln["name"], "ytd_actual": round(ytd, 2)})
    return out


def _targets(value) -> list[str]:
    if not value:
        return []
    return [value] if isinstance(value, str) else [v for v in value if v]


def budget_groups(mapping: dict) -> dict[str, str]:
    """Budget lines that one report line is matched to together, or that share a report
    line's match, are compared as one: each such budget line's group name, its lines
    joined with " + " in the order first seen. A line compared alone isn't listed."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x

    order: list[str] = []
    for value in mapping.values():
        names = _targets(value)
        for n in names:
            if n not in parent:
                order.append(n)
            find(n)
        for n in names[1:]:
            a, b = find(names[0]), find(n)
            if a != b:
                parent[b] = a
    members: dict[str, list[str]] = defaultdict(list)
    for n in order:
        members[find(n)].append(n)
    return {n: " + ".join(m) for m in members.values() if len(m) > 1 for n in m}


def _grouped(lines: list[dict], group: dict[str, str]) -> list[dict]:
    """The budget's lines with each group joined into one line where its first member is."""
    out, done = [], {}
    for b in lines:
        name = group.get(b["name"])
        if name is None:
            out.append(b)
        elif name in done:
            done[name]["annual"] = round(done[name]["annual"] + (b.get("annual") or 0.0), 2)
        else:
            done[name] = {**b, "name": name, "annual": b.get("annual") or 0.0}
            out.append(done[name])
    return out


def payments_over(year_statements: list[dict], latest: dict, approvals: list[dict], knobs: Knobs):
    """The latest month's payments at or over the threshold, each with the approval found
    for it (same amount, approved up to 60 days before it was paid, or within 5 after)."""
    out = []
    used: set[int] = set()
    for p in latest.get("payments", []):
        amount = p.get("amount") or 0
        if amount < knobs.threshold:
            continue
        paid = _d(p.get("date"))
        match = None
        for i, a in enumerate(approvals):
            if i in used or not _close(a["amount"], amount, CENT):
                continue
            when = _d(a.get("date"))
            if (
                paid is None
                or when is None
                or paid - timedelta(days=60) <= when <= paid + timedelta(days=5)
            ):
                match = a
                used.add(i)
                break
        out.append({**p, "approval": match.get("date") if match else ""})
    return out


def unpaid_approvals(year_statements: list[dict], approvals: list[dict], end: date) -> list[dict]:
    """Approvals from the last 60 days of the month (or after it) that no payment in any
    report matches yet: bills the board said yes to that are still to come out of cash."""
    paid = [p.get("amount") or 0 for s in year_statements for p in s.get("payments", [])]
    out = []
    for a in approvals:
        when = _d(a.get("date"))
        if when is None or when < end - timedelta(days=60):
            continue
        if any(_close(a["amount"], x, CENT) for x in paid):
            continue
        out.append(a)
    return out


def recurring_missing(year_statements: list[dict], latest: dict) -> list[dict]:
    """Payees paid in at least three earlier months of the year, about the same amount
    each time, with nothing to them in the latest month."""
    earlier = year_statements[:-1]
    if len(earlier) < 3:
        return []
    seen: dict[str, list[float]] = defaultdict(list)
    months: dict[str, set] = defaultdict(set)
    for s in earlier:
        for p in s.get("payments", []):
            key = p["payee"].lower()
            if key in ("an individual", "a board member") or not p.get("amount"):
                continue
            seen[key].append(p["amount"])
            months[key].add(s["period_end"][:7])
    now = {p["payee"].lower() for p in latest.get("payments", [])}
    out = []
    for key, amounts in seen.items():
        if len(months[key]) < 3 or key in now:
            continue
        typical = sorted(amounts)[len(amounts) // 2]
        if typical < 100 or sum(abs(a - typical) <= typical * 0.05 for a in amounts) < 3:
            continue
        name = next(
            p["payee"] for s in earlier for p in s.get("payments", []) if p["payee"].lower() == key
        )
        out.append({"payee": name, "typical": round(typical, 2), "months": len(months[key])})
    return sorted(out, key=lambda r: -r["typical"])


def duplicates(year_statements: list[dict], latest: dict) -> list[dict]:
    """Payments in the latest month that look paid twice: the same payee and amount twice
    that month, or the same payee and invoice number as an earlier payment this year."""
    out = []
    month = latest.get("payments", [])
    count: dict[tuple, int] = defaultdict(int)
    for p in month:
        count[(p["payee"].lower(), p.get("amount"))] += 1
    for (payee, amount), n in count.items():
        if n > 1 and amount and amount >= 100:
            out.append({"payee": payee, "amount": amount, "why": f"paid {n} times this month"})
    earlier = {
        (p["payee"].lower(), p["memo"].lower().strip())
        for s in year_statements[:-1]
        for p in s.get("payments", [])
        if len(p.get("memo", "").strip()) >= 6
    }
    for p in month:
        key = (p["payee"].lower(), p.get("memo", "").lower().strip())
        if key in earlier and (p.get("amount") or 0) >= 100:
            out.append(
                {
                    "payee": p["payee"],
                    "amount": p["amount"],
                    "why": "the same invoice was paid in an earlier month",
                }
            )
    return out


def stuck_accounts(year_statements: list[dict]) -> list[dict]:
    """Accounts other than reserves whose book balance hasn't moved in three or more
    reports in a row, up to the latest: often a sign that nobody is reconciling them."""
    if len(year_statements) < 3:
        return []
    out = []
    latest = year_statements[-1]
    for acct in latest.get("accounts", []):
        bal = acct.get("book_balance")
        if acct["kind"] == "reserve" or not bal:
            continue
        run = 0
        for s in reversed(year_statements):
            match = next((a for a in s.get("accounts", []) if a["name"] == acct["name"]), None)
            if match and _close(match.get("book_balance"), bal, CENT):
                run += 1
                since = s["period_end"]
            else:
                break
        if run >= 3:
            out.append({"name": acct["name"], "balance": bal, "reports": run, "since": since})
    return out


def bank_against_books(statements: list[dict], latest: dict) -> dict:
    """What the bank statements show against the books, worked out from the separately
    read pieces of the report (so nothing rests on one reading seeing both at once):

    - unrecorded: checks and debits that cleared the operating account with no entry in
      the check register or the journal (a fee or autopay booked as a journal entry), this
      month's or the three before (a check clears after it's written), matched by check
      number, else by amount;
    - deposits: the deposit list's total against the deposits on the operating statement;
    - unseen: transfers to reserves in the books with no matching deposit on the reserve
      statement within ten days, when a reserve statement is in the report.
    Empty when the report's bank pages listed no items."""
    items = latest.get("bank_items") or []
    end = _d(latest["period_end"])
    first = date(end.year, end.month, 1)
    before = first - timedelta(days=1)
    held = {(_d(s["period_end"]).year, _d(s["period_end"]).month) for s in statements}
    out: dict = {
        "unrecorded": [],
        "deposits": None,
        "unseen": [],
        "month_before_held": (before.year, before.month) in held,
        "month_before": month_label(before),
    }
    if not items:
        return out
    operating = [i for i in items if i.get("kind") in ("operating", "other")]
    recent = [s for s in statements if 0 <= (end - _d(s["period_end"])).days <= 125]
    by_number = {
        p["check_number"] for s in recent for p in s.get("payments", []) if p.get("check_number")
    }
    by_amount: dict[int, int] = defaultdict(int)
    for s in recent:
        for p in s.get("payments", []):
            if p.get("amount") is not None:
                by_amount[round(abs(p["amount"]) * 100)] += 1
    for s in recent:  # money moved between the association's own accounts
        for x in s.get("transfers", []):
            if x.get("from_kind") in ("operating", "other") and x.get("amount") is not None:
                by_amount[round(abs(x["amount"]) * 100)] += 1
        for j in s.get("journal_debits", []):  # paid by journal entry, with no check
            if j.get("kind", "operating") in ("operating", "other") and j.get("amount"):
                by_amount[round(abs(j["amount"]) * 100)] += 1
    for i in operating:
        if i["type"] not in ("check", "debit"):
            continue
        if i.get("check_number") and i["check_number"] in by_number:
            continue
        cents = round(i["amount"] * 100)
        if by_amount[cents] > 0:
            by_amount[cents] -= 1
            continue
        out["unrecorded"].append(i)
    booked = [d["amount"] for d in latest.get("deposits", []) if d.get("amount") is not None]
    banked = [i["amount"] for i in operating if i["type"] == "deposit"]
    if booked and banked:
        out["deposits"] = {
            "booked": round(sum(booked), 2),
            "banked": round(sum(banked), 2),
            "difference": round(sum(booked) - sum(banked), 2),
        }
    reserve_in = [
        i for i in items if i.get("kind") == "reserve" and i["type"] in ("deposit", "transfer_in")
    ]
    has_reserve_statement = any(b.get("kind") == "reserve" for b in latest.get("bank", []))
    if has_reserve_statement:
        for x in latest.get("transfers", []):
            if x.get("to_kind") != "reserve" or x.get("from_kind") == "reserve":
                continue
            when = _d(x.get("date"))
            seen = any(
                _close(i["amount"], x["amount"], CENT)
                and (
                    when is None or _d(i["date"]) is None or abs((_d(i["date"]) - when).days) <= 10
                )
                for i in reserve_in
            )
            if not seen:
                out["unseen"].append(x)
    return out


def _is_prepayment(line: dict, prepaid: float) -> bool:
    """Owners paying ahead, which a report can list beside its income and spending but
    which no budget line is for: named as a prepayment, or the receivables' own
    prepayment total."""
    name = line["name"].lower()
    return (
        "prepaid" in name
        or "prepay" in name
        or (prepaid > 0 and abs(abs(line["ytd_actual"]) - prepaid) < 0.01)
    )


def reserve_moves(year_statements: list[dict]) -> dict:
    """Money moved into reserves from operating, which is how a contribution is paid: this
    month's, and the year's across the reports held (a missing month's moves aren't
    counted). Opening balances brought over from a prior manager, interest and other
    entries into reserves aren't contributions."""

    def moved(s: dict) -> float:
        return sum(
            x.get("amount") or 0
            for x in s.get("transfers", [])
            if x.get("to_kind") == "reserve" and x.get("from_kind") == "operating"
        )

    return {
        "month": round(moved(year_statements[-1]), 2) if year_statements else 0.0,
        "ytd": round(sum(moved(s) for s in year_statements), 2),
        "months": len(year_statements),
    }


def reserve_rows(rows: list[dict], year_statements: list[dict], knobs: Knobs) -> None:
    """A reserve contribution in the budget is paid by moving money to reserves, which a
    manager's report often books as a transfer, not an expense line. Where no report line
    maps to it, its actual is the year's transfers to reserves, against the plan for the
    months whose reports are held."""
    moves = reserve_moves(year_statements)
    for r in rows:
        if r["kind"] != "reserve" or r["from"]:
            continue
        annual = r["annual"] or 0
        expected = round(annual * moves["months"] / 12, 2)
        diff = round(moves["ytd"] - expected, 2)
        r.update(
            ytd_actual=moves["ytd"],
            expected=expected,
            variance=diff,
            used=round(moves["ytd"] / annual * 100) if annual else None,
            status="behind"
            if expected
            and -diff >= knobs.over_floor
            and -diff >= expected * knobs.over_percent / 100
            else "ok",
            **{"from": ["transfers to reserves"]},
        )


def budget_compare(latest: dict, budget: dict | None) -> dict | None:
    """The adopted budget's totals by kind (its printed totals where it prints them), the
    manager's budget split the same way by the budget line each report line maps to, and
    whether the two agree on operating spending. unread lists where the lines read from
    the budget don't add up to the totals it prints."""
    if not budget or not budget.get("lines"):
        return None
    sums: dict[str, float] = defaultdict(float)
    kinds: dict[str, str] = {}
    for b in budget["lines"]:
        sums[b["kind"]] += b.get("annual") or 0.0
        kinds[b["name"]] = b["kind"]
    printed = dict(budget.get("totals") or {})
    if "operating" not in printed and {"total_expenses", "reserve"} <= printed.keys():
        printed["operating"] = round(printed["total_expenses"] - printed["reserve"], 2)
    adopted = {
        "operating": printed.get("operating", round(sums["expense"], 2)),
        "reserve": printed.get("reserve", round(sums["reserve"], 2)),
        "capital": printed.get("capital", round(sums["capital"], 2)),
    }
    unread = []
    for key, kind, words in (
        ("operating", "expense", "operating expenses"),
        ("reserve", "reserve", "the reserve contribution"),
        ("capital", "capital", "capital improvements"),
        ("income", "income", "income"),
    ):
        if key in printed and not _close(printed[key], sums[kind], 1.0):
            unread.append(
                f"its lines for {words} total {money(sums[kind])}, "
                f"but it prints {money(printed[key])}"
            )
    mapping = budget.get("map") or {}
    split: dict[str, float] = defaultdict(float)
    for ln in latest.get("lines", []):
        if ln["kind"] == "expense":
            first = (_targets(mapping.get(ln["name"])) or [""])[0]
            split[kinds.get(first, "expense")] += ln.get("annual_budget") or 0
    theirs_operating = round(split["expense"] + split["income"], 2)
    tol = max(1000, adopted["operating"] * 0.02)
    whole = sum(split.values())
    matches = (
        abs(theirs_operating - adopted["operating"]) <= tol
        or any(
            abs(whole - (adopted["operating"] + extra)) <= tol
            for extra in (
                adopted["reserve"],
                adopted["capital"],
                adopted["reserve"] + adopted["capital"],
            )
        )
        or ("total_expenses" in printed and abs(whole - printed["total_expenses"]) <= tol)
    )
    return {
        "adopted": adopted,
        "theirs_operating": theirs_operating,
        "theirs_reserve": round(split["reserve"], 2),
        "theirs_capital": round(split["capital"], 2),
        "matches": matches,
        "unread": unread,
    }


def _reserve_monthly(budget: dict | None) -> float | None:
    if not budget:
        return None
    total = sum((b.get("annual") or 0) for b in budget.get("lines", []) if b["kind"] == "reserve")
    return round(total / 12, 2) if total else None


# --- The review -------------------------------------------------------------------------


def _behind(row: dict) -> float:
    """What a unit owes that's more than 30 days old."""
    return round(sum(row.get(k) or 0 for k in ("days_31_60", "days_61_90", "over_90")), 2)


def _units_add_up(statement: dict) -> bool:
    """The units read off the owner pages add up to the report's own unpaid total (when
    it has one), so no unit was missed or misread."""
    units = statement.get("units") or []
    total = (statement.get("receivables") or {}).get("total_unpaid")
    return bool(units) and (total is None or _close(sum(u["unpaid"] for u in units), total))


def unit_arrears(
    statements: list[dict], watched: frozenset[str], knobs: Knobs
) -> tuple[list[dict], list[dict]]:
    """Each unit's arrears against the last report that listed units: which units the
    board already watches (their findings carry the board's words: `watched`), and which
    others fell further behind. Owners' names are never here; units are numbers only.

    - A watched unit is raised every month it owes, or paid off: whether it owes more,
      less or the same, so the board sees how it's going against what it knows.
    - Any other unit is raised when it owes at least knobs.unit_floor more than 30 days:
      two or more missed payments. One missed payment, owed 0 to 30 days, can be just
      when the report was run, so it isn't raised. Once the board says what it knows
      about a unit, the unit is watched instead.

    Returns (rows, flags): a row per unit raised, {unit, owed, behind, over_90, before}."""
    latest = statements[-1]
    if not latest.get("units"):
        return [], []
    flags: list[dict] = []
    if not _units_add_up(latest):
        _flag(
            flags,
            "units-unread",
            "info",
            "Arrears by unit couldn't be matched to the report's totals",
            "The units listed don't add up to the report's unpaid total, so no unit is "
            "named this month.",
        )
        return [], flags
    prev = next((s for s in reversed(statements[:-1]) if _units_add_up(s)), None)
    before = {u["unit"]: u for u in (prev or {}).get("units", [])}
    rows = []
    units = {u["unit"]: u for u in latest["units"]}
    for name in sorted(set(units) | (set(before) & watched), key=_unit_order):
        now = units.get(name) or {"unit": name, "unpaid": 0.0, "over_90": 0.0}
        was = before.get(name)
        owed, over = now.get("unpaid") or 0.0, now.get("over_90") or 0.0
        behind = _behind(now)
        title = ""
        level = "info"
        last = (was or {}).get("unpaid") or 0.0
        if name in watched and (owed > 0 or last > 0):
            if was is None:
                title = f"Unit {name} owes {money(owed)}, {money(over)} of it over 90 days"
            elif owed <= 0:
                title = f"Unit {name} has paid off what it owed ({money(last)} last report)"
            elif owed < last - CENT:
                title = (
                    f"Unit {name} paid down its balance: {money(owed)} owed, "
                    f"down from {money(last)}"
                )
            elif owed > last + CENT:
                title = (
                    f"Unit {name} owes more than last report: {money(owed)}, up from {money(last)}"
                )
                level = "ask" if behind - _behind(was) >= knobs.unit_floor else "info"
            else:
                title = f"Unit {name} still owes {money(owed)}, the same as last report"
        elif name not in watched and behind >= knobs.unit_floor:
            # A unit the last report didn't list owed nothing then.
            was_behind = _behind(was) if was is not None else 0.0
            level = "ask"
            if prev is not None and behind > was_behind + CENT:
                title = (
                    f"Unit {name} fell further behind: {money(behind)} more than 30 days "
                    f"overdue, up from {money(was_behind)}"
                )
            else:
                title = f"Unit {name} is {money(behind)} more than 30 days overdue"
        if not title:
            continue
        detail = f"Owes {money(owed)} in all, {money(over)} of it over 90 days"
        if was is not None:
            detail += (
                f"; last report {money(was.get('unpaid'))}, {money(was.get('over_90'))} over "
                "90 days"
            )
        _flag(flags, f"{UNIT_CHECK}{name}", level, title, detail + ".")
        rows.append(
            {
                "unit": name,
                "owed": owed,
                "behind": behind,
                "over_90": over,
                "before": (was or {}).get("unpaid"),
                "watched": name in watched,
            }
        )
    return rows, flags


def _unit_order(name: str) -> tuple:
    return (0, int(name)) if name.isdigit() else (1, name)


def review(
    statements: list[dict],
    budget: dict | None,
    approvals: list[dict],
    knobs: Knobs,
    watched: frozenset[str] = frozenset(),
):
    latest = statements[-1]
    end = _d(latest["period_end"])
    fy = fiscal_year_start(end, knobs.fiscal_start)
    year = [
        s for s in statements if fiscal_year_start(_d(s["period_end"]), knobs.fiscal_start) == fy
    ]
    start = books_start(year, fy)
    months = months_between(start, end)
    flags: list[dict] = []
    f: dict = {
        "period_end": latest["period_end"],
        "month": month_label(end),
        "manager": latest.get("manager", ""),
        "fiscal_year_start": fy.isoformat(),
        "books_start": start.isoformat(),
        "months_covered": months,
        "reports_this_year": [s["period_end"] for s in year],
    }

    # Cash, the bank and the reconciliations.
    recs = latest.get("reconciliations", [])
    banks = latest.get("bank", [])
    cash = []
    for a in latest.get("accounts", []):
        alike = [x for x in latest["accounts"] if x["kind"] == a["kind"]]
        rec = next(
            (
                r
                for r in recs
                if r["kind"] == a["kind"]
                and (
                    len(alike) == 1
                    or _close(r.get("book_balance"), a.get("book_balance"), 0.01)
                    or _same_account(a["name"], r["account"])
                )
            ),
            None,
        )
        bank = next(
            (
                b
                for b in banks
                if b["kind"] == a["kind"]
                and (len(alike) == 1 or _same_account(a["name"], b["matches"] + " " + b["account"]))
            ),
            None,
        )
        cash.append(
            {
                "name": a["name"],
                "kind": a["kind"],
                "book": a.get("book_balance"),
                "bank": bank.get("ending_balance") if bank else None,
                "lowest": bank.get("lowest_balance") if bank else None,
                "lowest_date": bank.get("lowest_date") if bank else "",
                "days_below_zero": bank.get("days_below_zero") if bank else 0,
                "overdraft_fees": bank.get("overdraft_fees_period") if bank else None,
                "overdraft_fees_ytd": bank.get("overdraft_fees_ytd") if bank else None,
                "reconciled": rec is not None,
                "difference": rec.get("difference") if rec else None,
            }
        )
    f["cash"] = cash
    f["total_cash"] = round(sum(c["book"] or 0 for c in cash), 2)
    operating = [c for c in cash if c["kind"] == "operating"]
    f["operating_book"] = round(sum(c["book"] or 0 for c in operating), 2) if operating else None
    f["reserve_book"] = round(sum(c["book"] or 0 for c in cash if c["kind"] == "reserve"), 2)

    for r in recs:
        diff = r.get("difference")
        if diff is None and None not in (r.get("reconciled_bank_balance"), r.get("book_balance")):
            diff = round(r["reconciled_bank_balance"] - r["book_balance"], 2)
        if diff is not None and abs(diff) > CENT:
            _flag(
                flags,
                f"rec-{r['account']}",
                "now",
                f"The {r['account']} reconciliation is off by {money(diff)}",
                "The bank and the books should agree once outstanding checks are counted.",
            )
    unreconciled = [
        c
        for c in cash
        if c["kind"] in ("operating", "reserve", "petty_cash")
        and not c["reconciled"]
        and (c["book"] or 0) > 0
    ]
    if unreconciled:  # one ask of management, naming each account
        n = len(unreconciled)
        _flag(
            flags,
            "norec",
            "ask",
            f"No bank reconciliation for {n} account{'s' if n != 1 else ''}"
            if n > 1
            else f"No bank reconciliation for {unreconciled[0]['name']}",
            "The report shows book balances but no reconciliation against the bank: "
            + "; ".join(f"{c['name']} {money(c['book'])}" for c in unreconciled)
            + ".",
        )
    for c in cash:
        if (c["days_below_zero"] or 0) > 0 or (c["lowest"] is not None and c["lowest"] < 0):
            _flag(
                flags,
                f"neg-{c['name']}",
                "now",
                f"{c['name']} went below zero at the bank",
                f"Its lowest balance was {money(c['lowest'])}"
                f"{' on ' + c['lowest_date'] if c['lowest_date'] else ''}.",
            )
        if (c["overdraft_fees"] or 0) > 0:
            _flag(
                flags,
                f"fees-{c['name']}",
                "now",
                f"The bank charged {money(c['overdraft_fees'])} in overdraft fees on {c['name']}",
            )

    # The bank against the books, from the separately read bank pages.
    cross = bank_against_books(statements, latest)
    f["bank_against_books"] = cross
    if cross["unrecorded"]:
        n = len(cross["unrecorded"])
        listed = "; ".join(
            f"{i['date']} {money(i['amount'])}"
            + (f" check {i['check_number']}" if i.get("check_number") else "")
            for i in cross["unrecorded"][:10]
        )
        if cross["month_before_held"]:
            _flag(
                flags,
                "bank-unrecorded",
                "ask",
                f"{n} payment{'s' if n != 1 else ''} cleared the bank with no entry in the "
                "check register",
                listed + ".",
            )
        else:  # a check written last month clears this month: it can't be told apart
            _flag(
                flags,
                "bank-unrecorded",
                "info",
                f"{n} payment{'s' if n != 1 else ''} cleared the bank with no entry in the "
                f"registers held, but the {cross['month_before']} report is missing",
                "Checks written that month would clear now, so these can't be checked until "
                f"it arrives: {listed}.",
            )
    d = cross["deposits"]
    if d and abs(d["difference"]) > max(100.0, 0.02 * max(d["booked"], d["banked"])):
        _flag(
            flags,
            "deposits-vs-bank",
            "ask",
            f"Deposits in the books and at the bank differ by {money(abs(d['difference']))}",
            f"The deposit list totals {money(d['booked'])}; the operating statement shows "
            f"{money(d['banked'])} deposited. A deposit made at month end can land the next "
            "month.",
        )
    for x in cross["unseen"]:
        _flag(
            flags,
            f"transfer-unseen-{x['date']}",
            "ask",
            f"A {money(x['amount'])} transfer to reserves isn't on the reserve statement",
            f"The books show it on {x['date'] or 'an unknown date'}; no matching deposit "
            "appears on the reserve statement within ten days.",
        )

    # Spending pace and runway: the average month's spending and income over the reports
    # held. Runway counts what comes in each month too: cash only runs out when spending
    # outruns income.
    spends = [
        s["totals"].get("expense_month")
        for s in year
        if (s["totals"].get("expense_month") or 0) > 0
    ]
    incomes = [
        s["totals"].get("income_month") for s in year if (s["totals"].get("income_month") or 0) > 0
    ]
    avg = round(sum(spends) / len(spends), 2) if spends else None
    avg_in = round(sum(incomes) / len(incomes), 2) if incomes else None
    f["average_month_spending"] = avg
    f["average_month_income"] = avg_in
    owed = unpaid_approvals(year, approvals, end)
    f["approved_not_paid"] = owed
    owed_total = round(sum(a["amount"] for a in owed), 2)
    if f["operating_book"] is not None and avg:
        after = round(f["operating_book"] - owed_total, 2)
        f["operating_after_approved"] = after
        net = round(avg - (avg_in or 0), 2)  # what the average month takes out, net
        f["average_month_net_spending"] = net
        f["cushion_months"] = round(after / avg, 1)
        f["runway_months"] = round(after / net, 1) if net > 0 else None
        detail = (
            f"{money(f['operating_book'])} in operating, less {money(owed_total)} approved "
            f"with no payment in the reports through {f['month']}, leaves {money(after)}. "
            f"An average month spends {money(avg)}"
            + (f" and brings in {money(avg_in)}." if avg_in else ".")
        )
        if after < 0:
            _flag(
                flags,
                "runway",
                "now",
                "Approved bills are more than the operating cash on the books",
                detail,
            )
        elif net > 0 and f["runway_months"] < 1:
            _flag(
                flags,
                "runway",
                "now",
                f"Operating cash lasts about {f['runway_months']} months at this pace",
                detail,
            )
        elif net > 0 and f["runway_months"] < 3:
            _flag(
                flags,
                "runway",
                "ask",
                f"Operating cash lasts about {f['runway_months']} months at this pace",
                detail,
            )
        elif after < avg * 0.5:  # income covers spending, but bills can come before it
            _flag(
                flags,
                "runway",
                "info",
                "Cash after approved bills is under half a month's spending",
                detail + " Income covers spending on average, so this is about timing.",
            )

    # The budget, mapped by us.
    if budget and budget.get("source") == "document" and budget.get("lines"):
        f["budget_source"] = "document"
        _flag(
            flags,
            "budget-guide",
            "info",
            "The budget was read from its document this month, not a confirmed reading guide",
            "A reading the board hasn't confirmed can come out differently next month. "
            "Confirm how to read the adopted budget on the Reading guides page, and every "
            "month will read it the same way.",
        )
    elif budget and budget.get("source") == "guide":
        f["budget_source"] = "guide"
        new = [n for n in budget.get("new_lines") or [] if n]
        if not budget.get("account_map"):
            _flag(
                flags,
                "account-map",
                "info",
                "The report's lines were matched to the budget by a reading the board hasn't "
                "confirmed",
                "Confirm which of the manager's report lines go with which budget lines on "
                "the Reading guides page, and every month will compare them the same way.",
            )
        elif new:
            _flag(
                flags,
                "account-map",
                "info",
                f"{len(new)} line(s) in this month's report aren't in the account map yet",
                f"{', '.join(new[:8])}. Until the account map says which budget line each "
                "goes with, they're listed as outside the budget. Add them on the Reading "
                "guides page.",
            )
    if budget and budget.get("unread"):
        f["budget_unread"] = True
        _flag(
            flags,
            "budget-read",
            "info",
            "The portal couldn't read the adopted budget this month",
            f"It found {budget.get('title') or 'the adopted budget'} but read no lines from it "
            "for the year, twice, so nothing was compared against it. Run the review again "
            "to try once more.",
        )
    rows, unmapped = budget_lines(latest, budget, months, knobs)
    f["outside_by_map"] = outside_by_map(latest, budget)
    reserve_rows(rows, year, knobs)
    f["budget_year"] = budget.get("year") if budget else None
    f["budget_lines"] = rows
    f["unmapped"] = unmapped
    for kind in ("income", "expense"):
        mine = [r for r in rows if r["kind"] == kind]
        if mine:
            f[kind] = {
                "annual": round(sum(r["annual"] for r in mine), 2),
                "ytd_actual": round(sum(r["ytd_actual"] for r in mine), 2),
                "expected": round(sum(r["expected"] for r in mine), 2),
            }
    for r in rows:
        if r["status"] == "over":
            _flag(
                flags,
                f"over-{r['name']}",
                knobs.budget_level,
                f"{r['name']} is over its budget for the year",
                f"{money(r['ytd_actual'])} spent against {money(r['annual'])} budgeted.",
            )
        elif r["status"] == "ahead":
            _flag(
                flags,
                f"ahead-{r['name']}",
                knobs.budget_level,
                f"{r['name']} is ahead of its budget",
                f"{money(r['ytd_actual'])} so far against {money(r['expected'])} expected by now "
                f"({r['used']}% of {money(r['annual'])}).",
            )
        elif r["status"] == "behind" and r["kind"] != "reserve":  # reserves: flagged below
            _flag(
                flags,
                f"behind-{r['name']}",
                knobs.budget_level,
                f"{r['name']} is behind its budget",
                f"{money(r['ytd_actual'])} so far against {money(r['expected'])} expected by now.",
            )
        elif r["status"] == "unbudgeted":
            _flag(
                flags,
                f"unbudgeted-{r['name']}",
                knobs.budget_level,
                f"{money(r['ytd_actual'])} spent on {r['name']}, which has no budget",
            )
    prepaid = abs((latest.get("receivables") or {}).get("prepayments") or 0)
    f["unmapped_prepayments"] = [u for u in unmapped if _is_prepayment(u, prepaid)]
    unmapped = [u for u in unmapped if not _is_prepayment(u, prepaid)]
    f["unmapped"] = unmapped
    big_unmapped = [u for u in unmapped if abs(u["ytd_actual"]) >= knobs.over_floor]
    if big_unmapped:
        _flag(
            flags,
            "unmapped",
            knobs.budget_level,
            "Spending that fits no line of the adopted budget",
            "; ".join(f"{u['name']} {money(u['ytd_actual'])}" for u in big_unmapped[:6]),
        )

    # The manager's own budget against the adopted one, like for like: a manager's report
    # often books the reserve contribution (and sometimes capital projects) as expense
    # lines, where the adopted budget lists them apart from operating spending.
    theirs = sum(
        (ln.get("annual_budget") or 0) for ln in latest.get("lines", []) if ln["kind"] == "expense"
    )
    f["manager_expense_budget"] = round(theirs, 2) if theirs else 0.0
    compare = budget_compare(latest, budget)
    f["budget_compare"] = compare
    if compare and theirs and not compare["matches"]:
        _flag(
            flags,
            "their-budget",
            "ask",
            "The manager's expense budget doesn't match the adopted budget",
            f"Their report budgets {money(compare['theirs_operating'])} for operating "
            f"spending; the adopted budget has {money(compare['adopted']['operating'])}"
            + (
                f" (their expense lines total {money(theirs)}, "
                f"{money(compare['theirs_reserve'])} of it the reserve contribution"
                + (
                    f" and {money(compare['theirs_capital'])} capital projects"
                    if compare["theirs_capital"]
                    else ""
                )
                + ")"
                if compare["theirs_reserve"] or compare["theirs_capital"]
                else ""
            )
            + ".",
        )
    if compare and compare["unread"]:
        _flag(
            flags,
            "budget-read",
            "info",
            "The portal's reading of the adopted budget doesn't add up to its totals",
            "; ".join(compare["unread"]) + ". Budget comparisons this month may be off.",
        )
    if "expense" in f and not theirs:
        _flag(
            flags,
            "their-budget",
            "ask",
            "The manager's report has no expense budget loaded",
            "So its own comparison checks income only. "
            "This review maps spending to the adopted budget itself.",
        )

    # Payments.
    f["payments_over"] = payments_over(year, latest, approvals, knobs)
    f["payments_total"] = round(sum(p.get("amount") or 0 for p in latest.get("payments", [])), 2)
    no_approval = [p for p in f["payments_over"] if not p["approval"]]
    if no_approval:
        _flag(
            flags,
            "approvals",
            "ask",
            f"{len(no_approval)} payment{'s' if len(no_approval) != 1 else ''} of "
            f"{money(knobs.threshold)} or more with no approval in the board's email",
            "; ".join(f"{p['payee']} {money(p['amount'])}" for p in no_approval[:6]),
        )
    f["duplicates"] = duplicates(year, latest)
    for d in f["duplicates"]:
        _flag(
            flags,
            f"dup-{d['payee']}-{d['amount']}",
            "now",
            f"{d['payee']} may have been paid twice",
            f"{money(d['amount'])}: {d['why']}.",
        )
    f["recurring_missing"] = recurring_missing(year, latest)
    for r in f["recurring_missing"][:4]:
        _flag(
            flags,
            f"missing-{r['payee']}",
            "ask",
            f"No payment to {r['payee']} this month",
            f"It was paid in {r['months']} earlier months, usually {money(r['typical'])}.",
        )
    if owed:
        f["approved_not_paid_total"] = owed_total

    # Reserves: what moved to reserves this year in the reports held, against the plan for
    # those months.
    moved = reserve_moves(year)
    f["reserve_transfer_month"] = moved["month"]
    f["reserve_transfer_ytd"] = moved["ytd"]
    f["reserve_months_held"] = moved["months"]
    monthly = _reserve_monthly(budget)
    f["reserve_contribution_monthly"] = monthly
    if monthly:
        planned = round(monthly * moved["months"], 2)
        f["reserve_planned_held"] = planned
        if moved["ytd"] + CENT < planned * 0.98:
            _flag(
                flags,
                "reserve-transfer",
                "ask",
                "Less has gone into reserves this year than the budget plans",
                f"{money(moved['ytd'])} moved to reserves in the {moved['months']} months of "
                f"reports held, against {money(planned)} planned for those months "
                f"({money(monthly)} a month).",
            )
    out_of_reserve = [
        x
        for x in latest.get("transfers", [])
        if x["from_kind"] == "reserve" and x["to_kind"] != "reserve"
    ]
    for x in out_of_reserve:
        _flag(
            flags,
            f"reserve-out-{x['date']}",
            "now",
            f"{money(x['amount'])} moved out of reserves",
            x.get("memo") or "",
        )

    # Receivables, totals only.
    r = latest.get("receivables") or {}
    prev = next(
        (
            s.get("receivables")
            for s in reversed(statements[:-1])
            if (s.get("receivables") or {}).get("balance") is not None
        ),
        None,
    )
    f["receivables"] = r
    f["receivables_before"] = prev
    if prev and r.get("over_90") is not None and prev.get("over_90") is not None:
        grew = round(r["over_90"] - prev["over_90"], 2)
        f["over_90_change"] = grew
        if grew >= knobs.over_floor:
            _flag(
                flags,
                "arrears",
                "ask",
                f"Arrears over 90 days grew by {money(grew)}",
                f"Now {money(r['over_90'])}, up from {money(prev['over_90'])} in the last report.",
            )

    # Each unit's arrears, where the report lists them.
    f["units"], unit_flags = unit_arrears(statements, watched, knobs)
    flags.extend(unit_flags)

    # Accounts nobody seems to touch, and months missing.
    f["stuck"] = stuck_accounts(year)
    for s in f["stuck"]:
        _flag(
            flags,
            f"stuck-{s['name']}",
            "ask",
            f"{s['name']} has shown {money(s['balance'])} for {s['reports']} reports",
            "A balance that never moves usually means the account isn't being reconciled.",
        )
    gone = missing_months(year, start, end)
    f["missing_months"] = [month_label(m) for m in gone]
    f["inferred_gaps"] = inferred_gaps(year)
    if gone:
        _flag(
            flags,
            "missing",
            "ask",
            f"No report seen for {', '.join(f['missing_months'])}",
            "The year-to-date figures still cover it; "
            "the month's own detail (payments, bank) is missing.",
        )

    # What couldn't be checked.
    problems = adds_up(latest)
    unverified = [ln["name"] for ln in latest.get("lines", []) if not ln.get("found", True)]
    f["not_adding_up"] = problems
    f["unverified_lines"] = unverified
    if problems:
        _flag(
            flags,
            "adds-up",
            "info",
            "Some of the report's lines don't add up to its totals",
            ", ".join(problems) + ". Those totals are taken from the report as printed.",
        )
    # The reader's own notes on the pages go to the automation as part of what it reads
    # (sources.py), not here: a finding is something the portal checked itself.
    order = {"now": 0, "ask": 1, "info": 2}
    flags.sort(key=lambda x: order[x["level"]])
    return f, flags
