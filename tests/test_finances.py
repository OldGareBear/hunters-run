"""Management's monthly financial report, and the automation parts built on it: run when
the report arrives, read it with owner pages cut, read the portal's calculations on it,
and email a board office. The monthly finance review is an automation made of them."""

from __future__ import annotations

from datetime import date, timedelta
from email.message import EmailMessage as Mime

import pytest
from fpdf import FPDF
from sqlalchemy import select

from app.config import get_settings
from app.db import utcnow
from app.models import (
    AutomationRun,
    EmailMessage,
    FinanceReport,
    FinanceReview,
    FinanceScan,
    InboundEmail,
)
from app.permissions import Role
from app.services import automation_reads as reads
from app.services import automations as auto
from app.services import explanations, offices
from app.services import scheduled_automations as sched
from app.services import weekly_review as wr
from app.services.finances import (
    assistant,
    calculate,
    checks,
    extract,
    intake,
    pdfs,
    reports,
    sources,
)
from app.services.weekly_review import ModelReply
from tests.test_head_starts import _doc
from tests.test_inbound_email import INBOX, FakeMailbox, _auth

OWNER = "JOHN Q. OWNERNAME"


def _pdf(month: str = "10/2026", owner_page: bool = True, extra: str = "") -> bytes:
    pdf = FPDF()
    pdf.set_font("Helvetica", size=10)
    pages = [
        f"Cash Balance Summary\nPost Month={month}\n1050 - CASH OPERATING $ 51,342.18\n"
        "1060 - CASH RESERVE $ 390,904.70\n$ 442,246.88",
        "Budget Comparison\nPeriod = Oct 2026\nCOMMON CHARGES 40,778.70 41,965.14\n"
        "CONTRACT LANDSCAPING 0.00 0.00 71,091.84\nTOTAL INCOME 47,007.42",
        "Check Register Report\n150 10/1/2026 PHILADELPHIA INSURANCE 7,015.84\n" + extra,
        "HUNTERS RUN HOA - OPERATING\nBank Reconciliation Report\n10/31/2026\n"
        "Balance Per Bank Statement 53,742.18\nReconciled Bank Balance 51,342.18",
    ]
    if owner_page:
        pages.append(
            "Unit OwnerCode Status Name Total Unpaid\nCharges\n0 - 30\ndays\nOver 90\ndays\n"
            f"001-0301 t0021905 Current {OWNER} 10,718.06 707.20\n"
            "Grand Total $29,882.75 $4,736.68 $4,213.28 $223.46 $20,709.33 $-13,097.01 $16,785.74\n"
            "Aged Receivables Report Detail by Owner"
        )
    for text in pages:
        pdf.add_page()
        pdf.multi_cell(0, 6, text)
    return bytes(pdf.output())


# --- Reading the PDF ----------------------------------------------------------------------


def test_a_report_is_recognised_and_its_owner_pages_cut_out():
    data = _pdf()
    texts = pdfs.page_texts(data)
    assert pdfs.looks_like_report(texts)
    prepared = pdfs.prepare(data)
    assert prepared.pages == 5 and prepared.dropped == [5]
    assert OWNER not in prepared.text
    assert OWNER not in pdfs.page_texts(prepared.pdf)[-1]
    totals = "\n".join(prepared.totals)
    assert "$29,882.75" in totals and "$20,709.33" in totals
    assert "OWNERNAME" not in totals and "0301" not in totals


def test_a_letter_isnt_a_report():
    pdf = FPDF()
    pdf.set_font("Helvetica", size=10)
    pdf.add_page()
    pdf.multi_cell(0, 6, "Dear board, the pool opens on May 24. Budget questions to Sam.")
    assert not pdfs.looks_like_report(pdfs.page_texts(bytes(pdf.output())))


# --- The checks ---------------------------------------------------------------------------


def _statement(
    month: int,
    *,
    income=40_000.0,
    expense=30_000.0,
    ytd_months=None,
    lines=None,
    payments=None,
    accounts=None,
    bank=None,
    recs=None,
    transfers=None,
    rec=None,
):
    n = ytd_months if ytd_months is not None else month - 2  # books from March
    end = date(2026, month + 1, 1) - timedelta(days=1) if month < 12 else date(2026, 12, 31)
    return {
        "period_end": end.isoformat(),
        "manager": "Example Management",
        "basis": "cash",
        "notes": [],
        "accounts": accounts
        or [
            {
                "name": "CASH OPERATING",
                "kind": "operating",
                "book_balance": 50_000.0,
                "found": True,
            },
            {"name": "CASH RESERVE", "kind": "reserve", "book_balance": 390_000.0, "found": True},
        ],
        "bank": bank or [],
        "reconciliations": recs
        if recs is not None
        else [
            {
                "account": "OPERATING",
                "kind": "operating",
                "as_of": end.isoformat(),
                "bank_balance": 52_000.0,
                "outstanding_checks": 2_000.0,
                "other_items": 0.0,
                "reconciled_bank_balance": 50_000.0,
                "book_balance": 50_000.0,
                "difference": 0.0,
            }
        ],
        "lines": lines
        or [
            {
                "name": "COMMON CHARGES",
                "kind": "income",
                "month_actual": income,
                "ytd_actual": income * n,
                "month_budget": None,
                "ytd_budget": None,
                "annual_budget": None,
                "found": True,
            },
            {
                "name": "CONTRACT LANDSCAPING",
                "kind": "expense",
                "month_actual": 11_000.0,
                "ytd_actual": 11_000.0 * n,
                "month_budget": None,
                "ytd_budget": None,
                "annual_budget": None,
                "found": True,
            },
            {
                "name": "INSURANCE",
                "kind": "expense",
                "month_actual": expense - 11_000.0,
                "ytd_actual": (expense - 11_000.0) * n,
                "month_budget": None,
                "ytd_budget": None,
                "annual_budget": None,
                "found": True,
            },
        ],
        "totals": {
            "income_month": income,
            "income_ytd": income * n,
            "expense_month": expense,
            "expense_ytd": expense * n,
        },
        "payments": payments
        if payments is not None
        else [
            {
                "date": end.isoformat(),
                "payee": "GREEN LAWNS INC",
                "amount": 11_000.0,
                "category": "LANDSCAPING",
                "memo": f"{month}/2026",
                "check_number": str(100 + month),
            },
        ],
        "transfers": transfers
        if transfers is not None
        else [
            {
                "date": end.isoformat(),
                "amount": 8_333.0,
                "from_kind": "operating",
                "to_kind": "reserve",
                "memo": "FUND RESERVE",
            }
        ],
        "receivables": rec
        or {
            "total_unpaid": 25_000.0,
            "days_0_30": 5_000.0,
            "days_31_60": 1_000.0,
            "days_61_90": 500.0,
            "over_90": 15_000.0,
            "prepayments": -8_000.0,
            "balance": 17_000.0,
        },
    }


BUDGET = {
    "year": 2026,
    "title": "2026 budget",
    "lines": [
        {
            "name": "Common Charges",
            "section": "Income",
            "kind": "income",
            "annual": 480_000.0,
            "found": True,
        },
        {
            "name": "Grounds Contract",
            "section": "Operating",
            "kind": "expense",
            "annual": 134_000.0,
            "found": True,
        },
        {
            "name": "Insurance",
            "section": "Administrative",
            "kind": "expense",
            "annual": 75_000.0,
            "found": True,
        },
        {
            "name": "Reserve contribution",
            "section": "Reserves",
            "kind": "reserve",
            "annual": 100_000.0,
            "found": True,
        },
    ],
    "map": {
        "COMMON CHARGES": "Common Charges",
        "CONTRACT LANDSCAPING": "Grounds Contract",
        "INSURANCE": "Insurance",
    },
}


def test_the_books_start_when_the_manager_took_over_and_pace_follows():
    year = [_statement(3, ytd_months=1), _statement(8), _statement(10)]
    figures, flags = checks.review(year, BUDGET, [], checks.Knobs())
    assert figures["books_start"] == "2026-03-01"
    assert figures["months_covered"] == 8  # March to October
    insurance = next(r for r in figures["budget_lines"] if r["name"] == "Insurance")
    assert insurance["ytd_actual"] == 19_000.0 * 8
    assert insurance["status"] == "over"  # 152,000 against 75,000 for the year
    # The budget is a projection made a year before: a line over it is for information,
    # unless the board says it needs the treasurer.
    assert any(f["id"] == "over-Insurance" and f["level"] == "info" for f in flags)
    _, urgent = checks.review(year, BUDGET, [], checks.Knobs(budget_level="now"))
    assert any(f["id"] == "over-Insurance" and f["level"] == "now" for f in urgent)
    # September and April to July are missing; September's figures come from the year to date.
    assert "September 2026" in figures["missing_months"]
    gap = figures["inferred_gaps"][-1]
    assert gap["months"] == 1 and gap["income"] == 40_000.0


def test_the_bank_going_negative_and_overdraft_fees_need_the_treasurer():
    bank = [
        {
            "account": "x6417",
            "matches": "operating",
            "kind": "operating",
            "statement_end": "2026-07-31",
            "beginning_balance": -13_925.28,
            "ending_balance": 31_457.39,
            "lowest_balance": -8_724.32,
            "lowest_date": "2026-07-01",
            "days_below_zero": 6,
            "overdraft_fees_period": 105.0,
            "overdraft_fees_ytd": 105.0,
            "returned_fees_period": 0.0,
        }
    ]
    figures, flags = checks.review([_statement(7, bank=bank)], BUDGET, [], checks.Knobs())
    ids = {f["id"]: f["level"] for f in flags}
    assert ids["neg-CASH OPERATING"] == "now" and ids["fees-CASH OPERATING"] == "now"
    assert figures["cash"][0]["lowest"] == -8_724.32


def test_a_reconciliation_that_doesnt_balance_and_an_account_with_none():
    recs = [
        {
            "account": "OPERATING",
            "kind": "operating",
            "as_of": "2026-10-31",
            "bank_balance": 52_000.0,
            "outstanding_checks": 2_000.0,
            "other_items": 0.0,
            "reconciled_bank_balance": 50_000.0,
            "book_balance": 49_900.0,
            "difference": None,
        }
    ]
    _, flags = checks.review([_statement(10, recs=recs)], BUDGET, [], checks.Knobs())
    ids = {f["id"]: f for f in flags}
    assert ids["rec-OPERATING"]["level"] == "now" and "$100.00" in ids["rec-OPERATING"]["title"]
    assert ids["norec"]["level"] == "ask" and "CASH RESERVE" in ids["norec"]["title"]
    assert not any(i.startswith("note-") for i in ids)  # the reader's notes aren't findings


def test_payments_are_matched_to_approvals_and_unpaid_approvals_count_against_cash():
    pay = [
        {
            "date": "2026-10-16",
            "payee": "ENERGY PAVING",
            "amount": 2_400.0,
            "category": "R&M",
            "memo": "1895",
            "check_number": "153",
        },
        {
            "date": "2026-10-20",
            "payee": "BIG ROOFING",
            "amount": 9_000.0,
            "category": "R&M",
            "memo": "77",
            "check_number": "154",
        },
    ]
    approvals = [
        {"date": "2026-10-15", "amount": 2_400.0},
        {"date": "2026-10-28", "amount": 26_500.0},
    ]
    figures, flags = checks.review(
        [_statement(10, payments=pay, income=20_000.0)],
        BUDGET,
        approvals,
        checks.Knobs(threshold=2_000),
    )
    by_payee = {p["payee"]: p["approval"] for p in figures["payments_over"]}
    assert by_payee == {"ENERGY PAVING": "2026-10-15", "BIG ROOFING": ""}
    assert any(f["id"] == "approvals" and "BIG ROOFING" in f["detail"] for f in flags)
    assert figures["approved_not_paid"] == [{"date": "2026-10-28", "amount": 26_500.0}]
    # 50,000 less 26,500 owed, against an average month that spends 30,000 and brings
    # in 20,000: 10,000 a month net.
    assert figures["runway_months"] == 2.4
    assert any(f["id"] == "runway" and f["level"] == "ask" for f in flags)


def test_a_regular_payee_missing_this_month_and_a_balance_that_never_moves():
    def accounts(month):
        return [
            {
                "name": "CASH OPERATING",
                "kind": "operating",
                "book_balance": 40_000.0 + month,
                "found": True,
            },
            {"name": "PETTY CASH", "kind": "petty_cash", "book_balance": 3_313.38, "found": True},
        ]

    year = [_statement(m, accounts=accounts(m)) for m in (6, 7, 8)]
    year.append(_statement(10, accounts=accounts(10), payments=[]))
    figures, flags = checks.review(year, BUDGET, [], checks.Knobs())
    assert figures["recurring_missing"][0]["payee"] == "GREEN LAWNS INC"
    assert figures["stuck"][0]["name"] == "PETTY CASH" and figures["stuck"][0]["reports"] == 4
    assert {"missing-GREEN LAWNS INC", "stuck-PETTY CASH"} <= {f["id"] for f in flags}


def test_reserve_transfers_are_held_to_the_budget_and_arrears_trend_is_totals_only():
    before = _statement(8)
    now = _statement(
        10,
        transfers=[],
        rec={
            "total_unpaid": 30_000.0,
            "days_0_30": 5_000.0,
            "days_31_60": 4_000.0,
            "days_61_90": 200.0,
            "over_90": 20_700.0,
            "prepayments": -13_000.0,
            "balance": 17_000.0,
        },
    )
    figures, flags = checks.review([before, now], BUDGET, [], checks.Knobs())
    ids = {f["id"] for f in flags}
    assert "reserve-transfer" in ids and "arrears" in ids
    assert figures["over_90_change"] == 5_700.0


def test_a_budget_figure_not_printed_in_the_budget_is_marked():
    text = "Grounds Contract 134,000.00 138,000.00\nInsurance 75,000.00 115,066.66"
    data = {
        "lines": [
            {
                "name": "Grounds Contract",
                "section": "Operating",
                "kind": "expense",
                "annual": 134000,
            },
            {"name": "Insurance", "section": "Admin", "kind": "expense", "annual": 80000},
        ],
        "map": [
            {"report_line": "INSURANCE", "budget_line": "Insurance"},
            {"report_line": "X", "budget_line": "Nope"},
        ],
    }
    b = assistant.clean_budget(data, text, 2026, [{"name": "INSURANCE", "kind": "expense"}])
    assert [ln["found"] for ln in b["lines"]] == [True, False]
    assert b["map"] == {"INSURANCE": "Insurance"}


def test_a_budget_s_printed_totals_are_kept_only_where_printed_and_capital_is_its_own_kind():
    text = "TOTAL EXPENSES 471,511.00 539,552.70\nChase covers and chimney caps 30,000.00"
    data = {
        "lines": [
            {"name": "Chase covers", "section": "Capital", "kind": "capital", "annual": 30000}
        ],
        "map": [],
        "totals": {"total_expenses": 471_511, "reserve": 99_999, "operating": None},
    }
    b = assistant.clean_budget(data, text, 2026, [])
    assert b["lines"][0]["kind"] == "capital"
    assert b["totals"] == {"total_expenses": 471_511.0}  # 99,999 isn't printed


def test_a_budget_read_from_another_year_s_column_counts_as_unread():
    text = "Accounting 3,000.00 7,500.00"
    data = {
        "column": "Final Budget 2027 (4% Inc.)",
        "lines": [{"name": "Accounting", "section": "Admin", "kind": "expense", "annual": 7500}],
        "map": [],
        "totals": {},
    }
    assert assistant.clean_budget(data, text, 2026, [])["lines"] == []
    data["column"] = "Approved Budget 2026"
    data["lines"][0]["annual"] = 3000
    assert assistant.clean_budget(data, text, 2026, [])["lines"][0]["annual"] == 3000.0


# --- End to end: the finance review as an automation -------------------------------------

REVIEW_WROTE = (
    "When management's monthly financial report reaches the board's email, read it with the "
    "budget comparison, cash, payments and reserves, and email the Treasurer what needs a look."
)


class FakeModel:
    """The model that reads reports and the budget (app/services/helpers/runs). A report's
    pieces arrive at once; each gets its section's share of that month's statement."""

    def __init__(self, statements: list[dict], fail: tuple[str, ...] = ()):
        self.by_month = {s["period_end"][5:7] + "/" + s["period_end"][:4]: s for s in statements}
        self.fail = set(fail)
        self.calls: list[dict] = []

    def ask(self, *, model, system, prompt, schema, pdfs=None, max_tokens=None, **how):
        self.calls.append({"system": system, "prompt": prompt, "pdfs": pdfs or []})
        key = next((k for k in extract.FIELDS if system == extract.system_for(k)), None)
        if key is not None:
            if key in self.fail:
                raise RuntimeError(f"the {key} piece failed")
            month = next(m for m in self.by_month if m in prompt)
            st = self.by_month[month]
            data = {f: st.get(f, [] if f != "period_end" else "") for f in extract.FIELDS[key]}
        else:
            assert system.startswith(assistant.BUDGET_PROMPT[:40])
            data = {
                "lines": [{k: v for k, v in b.items() if k != "found"} for b in BUDGET["lines"]],
                "map": [{"report_line": r, "budget_line": b} for r, b in BUDGET["map"].items()],
            }
        return ModelReply(data, model=model, input_tokens=10_000, output_tokens=2_000)

    def report_calls(self) -> list[dict]:
        return [c for c in self.calls if not c["system"].startswith(assistant.BUDGET_PROMPT[:40])]


class Writer:
    """The assistant that turns what was written into a card, and writes each run's email."""

    def __init__(self, card: dict, lines: list[tuple[str, str]]):
        self.card = card
        self.lines = lines  # (text, title of the record it cites)
        self.prompts: list[str] = []

    def review(self, *, system, prompt, schema=None):
        if "set up automations" in system:
            return ModelReply(self.card, model="claude-test")
        self.prompts.append(prompt)
        out = []
        for text, title in self.lines:
            key = next(
                ln.split('key="')[1].split('"')[0]
                for ln in prompt.splitlines()
                if ln.startswith("<record") and title in ln
            )
            out.append({"text": text, "sources": [key]})
        data = {"nothing_to_say": False, "subject": "October finances", "lines": out, "todos": []}
        return ModelReply(data, model="claude-test")


def _review_card(**kw) -> dict:
    card = {
        "understood": True, "problem": "", "name": "Monthly finance review",
        "trigger": "schedule", "senders": [], "test": "", "note_ask": "",
        "schedule": {"every": "report", "report": "financial", "weekday": 0, "day": 1,
                     "hour": 7, "days_before": 0},
        "reads": list(reads.BOARD_ONLY), "does": ["email"], "to": ["office:treasurer"],
        "ask": "Tell the treasurer what needs a look, then what to ask management.",
        "approval": {"kind": "first", "count": 2},
    }  # fmt: skip
    card.update(kw)
    return card


@pytest.fixture
def treasurer(db, make_user):
    offices.offices(db)
    user = make_user(Role.BOARD, "treasurer@example.com", "Terry Treasurer")
    user.offices = ["treasurer"]
    make_user(Role.BOARD, "other@example.com", "Other Board")
    make_user(Role.MANAGEMENT, "pm@manager.example", "Property Manager")
    db.commit()
    return user


def _keep(db, month: str) -> FinanceReport:
    r = intake.keep(
        db, filename=f"report {month}.pdf", data=_pdf(month), from_email="treasurer@example.com"
    )
    db.commit()
    return r


def _automation(db, monkeypatch, lines=(), **card):
    writer = Writer(_review_card(**card), list(lines))
    monkeypatch.setattr(wr, "get_reviewer", lambda: writer)
    row = auto.save_draft(db, None, REVIEW_WROTE, auto.compile_card(db, REVIEW_WROTE))
    auto.set_status(row, auto.ON)
    db.commit()
    return row, writer


def _budget_and_approval(db):
    _doc(
        db,
        "2026 Budget",
        "Common Charges 480,000.00\nGrounds Contract 134,000.00\nInsurance 75,000.00\n"
        "Reserve contribution 100,000.00",
        "finance.budgets",
    )
    db.add(
        InboundEmail(
            message_id="<a@x>",
            from_email="pm@manager.example",
            subject="Approval",
            body="Date: 2026-10-30\n"
            "Please approve invoice in the amount of $11,000.00 for grounds.",
            sent_at=utcnow(),
            audience="board",
        )
    )
    db.commit()


def _mails(db):
    return list(db.scalars(select(EmailMessage).where(EmailMessage.kind == "automation_message")))


def test_the_finance_review_is_an_automation_card(db, treasurer, monkeypatch):
    row, _ = _automation(db, monkeypatch)
    assert row.trigger == "schedule" and row.schedule == {"every": "report", "report": "financial"}
    assert row.recipients == ["office:treasurer"] and sched.reaches_board(row)
    words = sched.describe(row)
    assert words["when"] == "When management's monthly financial report reaches the board's email"
    assert words["does"].startswith("Emails the Treasurer")
    assert "tables" in words["does"] and "adopted budget" in words["reads"]


def test_what_reads_the_board_s_finances_cant_email_management(db, treasurer, monkeypatch):
    writer = Writer(_review_card(to=["management"]), [])
    monkeypatch.setattr(wr, "get_reviewer", lambda: writer)
    with pytest.raises(auto.CompileError):
        auto.compile_card(db, REVIEW_WROTE)
    # And read for management, they hold nothing, whatever the card says.
    assert reads.read(db, list(reads.BOARD_ONLY), ["management"]).sources == []


def test_an_office_nobody_holds_isnt_a_recipient_and_unknown_offices_are_dropped(
    db, treasurer, monkeypatch
):
    writer = Writer(_review_card(to=["office:treasurer", "office:king", "owners"]), [])
    monkeypatch.setattr(wr, "get_reviewer", lambda: writer)
    card = auto.compile_card(db, REVIEW_WROTE)
    assert card.recipients == ("office:treasurer",)


def test_the_report_runs_the_review_once_and_only_the_treasurer_gets_it(
    db, treasurer, outbox, monkeypatch
):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    _budget_and_approval(db)
    row, writer = _automation(
        db,
        monkeypatch,
        lines=[
            ("Insurance is over its budget for the year.", "Against the adopted budget"),
            ("Operating cash covers the bills approved and not yet paid.", "Cash, reconciliations"),
            ("Reserves are short by $99,999.99.", "Reserves and arrears"),  # not a real figure
        ],
    )
    assert sched.needs_reports(db)
    for m in ("08/2026", "10/2026"):
        _keep(db, m)
    model = FakeModel([_statement(8), _statement(10)])
    reports.run(db, model=model, background=False)  # reads August; October still waits
    assert sched.run_due(db).checked == 0  # it waits until every report is read
    reports.run(db, model=model, background=False)  # reads October
    monkeypatch.setattr(reports, "_model", lambda: model)
    assert sched.run_due(db).checked == 1
    run = db.scalar(select(AutomationRun))
    assert run.message_key == "report:financial:2026-10-31" and run.status == auto.SENT
    assert len(run.facts) == 2  # the line with an amount no figure holds wasn't sent
    assert {t["title"] for t in run.tables} >= {"Against the adopted budget, year to date", "Cash"}
    # The owner page never reached the model, nor the email.
    for call in model.report_calls():
        assert OWNER not in call["prompt"]
        assert all(OWNER not in "\n".join(pdfs.page_texts(p)) for p in call["pdfs"])
    assert all(OWNER not in p for p in writer.prompts)
    from app.email.outbox import deliver_pending

    deliver_pending(db)
    mail = [m for m in outbox if m.subject.endswith("October finances")]
    assert [m.to for m in mail] == ["treasurer@example.com"]
    assert "Insurance is over its budget" in mail[0].text and "Grounds Contract" in mail[0].html
    assert OWNER not in mail[0].text and OWNER not in mail[0].html
    assert sched.run_due(db).checked == 0  # once per month's report
    assert db.scalar(select(FinanceReview)).period_end == date(2026, 10, 31)
    from app.usecases.automations import _status_words

    assert _status_words(run) == "Emailed to the Treasurer"


def test_with_nobody_in_the_office_nobody_is_emailed(db, make_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    make_user(Role.ADMIN, "admin@example.com")
    make_user(Role.BOARD, "board@example.com")
    _automation(db, monkeypatch, lines=[("Cash is fine.", "Cash, reconciliations")])
    _keep(db, "10/2026")
    model = FakeModel([_statement(10)])
    reports.run(db, model=model, background=False)
    monkeypatch.setattr(reports, "_model", lambda: model)
    sched.run_due(db)
    run = db.scalar(select(AutomationRun))
    assert run.status == auto.FAILED and "office" in run.reason
    assert _mails(db) == []


def test_an_old_report_starts_nothing(db, treasurer, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    _automation(db, monkeypatch, lines=[("Cash is fine.", "Cash, reconciliations")])
    r = _keep(db, "10/2026")
    r.received_at = utcnow() - timedelta(days=60)
    db.commit()
    reports.run(db, model=FakeModel([_statement(10)]), background=False)
    assert sched.run_due(db).checked == 0


def test_with_no_automation_that_needs_them_reports_arent_read(db, treasurer):
    assert not sched.needs_reports(db)


def test_the_calculations_are_worked_out_once_a_month(db, treasurer, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    _keep(db, "10/2026")
    model = FakeModel([_statement(10)])
    reports.run(db, model=model, background=False)
    first = calculate.for_latest(db, model=model)
    assert calculate.for_latest(db, model=model).id == first.id
    assert len(model.calls) - len(model.report_calls()) <= 1


# --- The inbox ----------------------------------------------------------------------------


def _message(
    sender: str, pdf: bytes | None, *, nested=False, auth=True, mid="<r1@mail.example>"
) -> bytes:
    m = Mime()
    if auth:
        m["Authentication-Results"] = _auth(sender.split("@")[1])
    m["From"] = sender
    m["To"] = INBOX
    m["Subject"] = "Fwd: 149 MGMT RPT 10/2026"
    m["Message-ID"] = mid
    m.set_content("See attached." + " " * 30_000)
    if pdf and nested:
        inner = Mime()
        inner["From"] = "reports@manager.example"
        inner["Subject"] = "MGMT RPT"
        inner.set_content("Attached please find the report.")
        inner.add_attachment(
            pdf, maintype="application", subtype="pdf", filename="REPORT 2026-10.pdf"
        )
        m.add_attachment(inner)
    elif pdf:
        m.add_attachment(pdf, maintype="application", subtype="pdf", filename="REPORT 2026-10.pdf")
    return m.as_bytes()


@pytest.fixture
def inbox_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "inbox_address", INBOX)
    monkeypatch.setattr(s, "inbox_app_password", "app-password")


def test_a_forwarded_report_from_a_board_member_is_kept_once(db, treasurer, inbox_on):
    raw = _message("treasurer@example.com", _pdf(), nested=True)
    box = FakeMailbox([raw])
    assert intake.scan(db, mailbox=box) == 1
    report = db.scalar(select(FinanceReport))
    assert report.filename == "REPORT 2026-10.pdf" and report.from_email == "treasurer@example.com"
    assert intake.scan(db, mailbox=FakeMailbox([raw])) == 0  # looked at once
    assert db.scalar(select(FinanceScan.outcome)) == "1 reports"


def test_a_stranger_a_forged_sender_and_a_letter_are_not_kept(db, treasurer, inbox_on):
    letter = FPDF()
    letter.set_font("Helvetica", size=10)
    letter.add_page()
    letter.multi_cell(0, 6, "Dear board, a letter.")
    box = FakeMailbox(
        [
            _message("stranger@else.example", _pdf(), mid="<s@x>"),
            _message("treasurer@example.com", _pdf(), auth=False, mid="<f@x>"),
            _message("treasurer@example.com", bytes(letter.output()), mid="<l@x>"),
        ]
    )
    assert intake.scan(db, mailbox=box) == 0
    assert db.scalar(select(FinanceReport)) is None


def test_a_long_answer_is_streamed_so_the_sdk_doesnt_refuse_it(monkeypatch):
    """Reading a whole report asks for up to 32,000 tokens, which the SDK refuses to wait
    for without streaming."""
    from types import SimpleNamespace

    from app.services.helpers import runs

    seen = {}

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_final_message(self):
            return SimpleNamespace(
                stop_reason="end_turn",
                model="claude-test",
                usage=SimpleNamespace(input_tokens=5, output_tokens=7),
                content=[SimpleNamespace(type="text", text='{"ok": true}')],
            )

    class Messages:
        def stream(self, **kwargs):
            seen.update(kwargs)
            return Stream()

        def create(self, **kwargs):
            raise AssertionError("not streamed")

    helper = runs.AnthropicHelper.__new__(runs.AnthropicHelper)
    helper.settings = get_settings()
    helper.client = SimpleNamespace(messages=Messages())
    reply = helper.ask(
        model="claude-test", system="s", prompt="p", schema={"type": "object"},
        pdfs=[b"%PDF-1.4"], max_tokens=32_000,
    )  # fmt: skip
    assert reply.data == {"ok": True} and seen["max_tokens"] == 32_000


def _sse(text: str) -> bytes:
    """A streamed Messages API answer whose text is `text`, as the API sends it."""
    import json as _json

    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test",
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 11, "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": 9}}),
        ("message_stop", {"type": "message_stop"}),
    ]  # fmt: skip
    return "".join(f"event: {e}\ndata: {_json.dumps(d)}\n\n" for e, d in events).encode()


def test_the_real_sdk_takes_a_whole_report_request(monkeypatch):
    """The real Anthropic SDK, with only the network replaced: it builds and sends a
    report-sized request (32,000 tokens, a PDF attached, the JSON format) and reads the
    streamed answer. The SDK refused exactly this before the helper streamed."""
    import json as _json

    import anthropic
    import httpx2 as httpx

    from app.services.helpers import runs

    sent: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = _json.loads(request.content)
        sent.append(body)
        assert body["stream"] is True
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse('{"ok": true}')
        )

    helper = runs.AnthropicHelper.__new__(runs.AnthropicHelper)
    helper.settings = get_settings()
    helper.client = anthropic.Anthropic(
        api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(handle))
    )
    reply = helper.ask(
        model="claude-sonnet-5-5", system=extract.system_for("bank"), prompt="p",
        schema=extract.section_schema("bank"), pdfs=[_pdf()], max_tokens=32_000,
    )  # fmt: skip
    assert reply.data == {"ok": True} and reply.output_tokens == 9
    body = sent[0]
    assert body["max_tokens"] == 32_000
    assert body["messages"][0]["content"][0]["type"] == "document"
    assert body["output_config"]["format"]["type"] == "json_schema"
    # And the same request without streaming is what the SDK refused on the first night.
    with pytest.raises(ValueError, match="Streaming is required"):
        helper.client.messages.create(
            model="claude-sonnet-5-5", max_tokens=32_000,
            messages=[{"role": "user", "content": "p"}],
        )  # fmt: skip


# --- Reading in pieces --------------------------------------------------------------------


def _sectioned_pdf() -> bytes:
    pdf = FPDF()
    pdf.set_font("Helvetica", size=10)
    pages = [
        "MANAGEMENT REPORT\nHUNTERS RUN HOMEOWNERS ASSOCIATION\nPERIOD: 10/2026",  # a cover
        "Cash Balance Summary\n1050 - CASH OPERATING $ 51,342.18",
        "PTD Actual PTD Budget YTD Actual\nCOMMON CHARGES 40,778.70",
        "Deposit Summary\nPeriod: 10/2026\n10/11/2026 573.04",
        "Page 2 of 2\n149-op - OPERATING 10/20/2026 1,314.40",  # continues the deposits
        "Check Register Report\n150 10/1/2026 PHILADELPHIA INSURANCE 7,015.84",
        "Unit OwnerCode Status Name Total Unpaid\nCharges\n0 - 30\ndays\nOver 90\ndays\n"
        f"001-0301 t0021905 Current {OWNER} 10,718.06\nGrand Total $29,882.75 $20,709.33",
        "Vendor Code - Name Invoice Current 0 - 30 31 - 60 61 - 90 Over 90",
        "",  # a scanned bank page: no text
        "Page 10 of 10",  # another, with only its page number
    ]
    from PIL import Image

    scan = Image.new("RGB", (40, 40), "white")
    for text in pages:
        pdf.add_page()
        if text:
            pdf.multi_cell(0, 6, text)
        if len(text) < 20:  # the two scanned pages
            pdf.image(scan, x=10, y=30, w=100)
    return bytes(pdf.output())


def test_a_report_is_split_into_its_sections_by_their_headings():
    prepared = pdfs.prepare(_sectioned_pdf())
    assert prepared.dropped == [7]
    got = {s.key: s.pages for s in prepared.sections}
    assert got == {"summary": [1, 2, 3], "activity": [4, 5, 6], "owed": [8], "bank": [9, 10]}
    for s in prepared.sections:
        assert OWNER not in s.text and len(pdfs.page_texts(s.pdf)) == len(s.pages)
    keys = [p.key for p in extract.pieces(prepared)]
    assert sorted(keys) == ["activity", "bank", "owed", "summary"]
    owed = next(p for p in extract.pieces(prepared) if p.key == "owed")
    prompt = extract.build_prompt(prepared, "r.pdf", owed)
    assert "$29,882.75" in prompt and OWNER not in prompt
    # The other pieces don't get the owner totals.
    summary = next(p for p in extract.pieces(prepared) if p.key == "summary")
    assert "$29,882.75" not in extract.build_prompt(prepared, "r.pdf", summary)


def test_each_piece_fills_only_its_own_fields_and_they_merge_into_one_statement():
    assert set(extract.section_schema("bank")["properties"]) == {
        "bank",
        "reconciliations",
        "bank_items",
        "notes",
    }
    merged = extract.merge(
        {
            "summary": {"period_end": "2026-10-31", "accounts": [{"name": "A"}], "notes": ["s"]},
            "activity": {"period_end": "2026-09-30", "payments": [], "notes": ["a"]},
            "bank": {"bank_items": [{"type": "check"}], "notes": ["b"]},
        }
    )
    assert merged["period_end"] == "2026-10-31"  # the summary's month wins
    assert merged["notes"] == ["s", "a", "b"] and merged["bank_items"] == [{"type": "check"}]


def test_a_piece_that_fails_retries_the_report_then_is_kept_without_it(db, treasurer, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    r = _keep(db, "10/2026")
    model = FakeModel([_statement(10)], fail=("bank",))
    for _ in range(reports.MAX_ATTEMPTS - 1):
        reports.run(db, model=model, background=False)
        db.refresh(r)
        assert r.status == "new" and "bank" in r.error
    reports.run(db, model=model, background=False)  # the last try keeps what was read
    db.refresh(r)
    assert r.status == "read"
    assert any("bank statements" in n for n in r.statement["notes"])


# --- The bank against the books -----------------------------------------------------------


def _item(kind, typ, amount, day="2026-10-15", number=""):
    return {"kind": kind, "date": day, "type": typ, "amount": amount, "check_number": number,
            "description": ""}  # fmt: skip


def test_the_bank_statement_is_checked_against_the_register_deposits_and_journal():
    tree = {"date": "2026-09-28", "payee": "TREE CO", "amount": 812.5, "category": "",
            "memo": "", "check_number": "140"}  # fmt: skip
    sept = _statement(9, payments=[tree])
    octo = _statement(10)
    octo["deposits"] = [{"date": "2026-10-11", "amount": 20_000.0, "memo": "batch"}]
    octo["bank"] = [{"kind": "reserve", "account": "x1234"}]
    octo["bank_items"] = [
        _item("operating", "check", 11_000.0, number="110"),  # in this month's register
        _item("operating", "check", 812.5, number="140"),  # written last month
        _item("operating", "debit", 4_321.0),  # in no register
        _item("operating", "deposit", 15_000.0),
        _item("reserve", "deposit", 1_000.0),  # not the 8,333 transfer
    ]
    figures, flags = checks.review([sept, octo], BUDGET, [], checks.Knobs())
    cross = figures["bank_against_books"]
    assert [i["amount"] for i in cross["unrecorded"]] == [4_321.0]
    assert cross["deposits"]["difference"] == 5_000.0
    assert [x["amount"] for x in cross["unseen"]] == [8_333.0]
    ids = {f["id"] for f in flags}
    assert {"bank-unrecorded", "deposits-vs-bank", "transfer-unseen-2026-10-31"} <= ids


def test_with_no_bank_items_nothing_is_cross_checked():
    figures, flags = checks.review([_statement(10)], BUDGET, [], checks.Knobs())
    assert figures["bank_against_books"]["unrecorded"] == []
    assert not {f["id"] for f in flags} & {"bank-unrecorded", "deposits-vs-bank"}


# --- The fixes after the first live review -----------------------------------------------


def test_a_budget_s_approved_column_isnt_an_approval_and_an_ask_and_its_yes_count_once():
    budget_table = (
        "Line                Approved Budget 2026   Proposed 2027\n"
        "Common Charges      $503,581.74            $514,581.74\n"
        "Grounds Contract    $134,000.00            $134,000.00\n"
    )
    assert calculate.approvals_in(budget_table, date(2026, 12, 1), 2_500) == []
    # Approval words with no bill in the message aren't an approval either.
    assert (
        calculate.approvals_in("We approved the minutes. $9,000.00", date(2026, 10, 1), 2_500) == []
    )
    ask = calculate.approvals_in(
        "Please approve the attached invoice from the tree company for $8,111.87.",
        date(2026, 10, 28),
        2_500,
    )
    yes = calculate.approvals_in(
        "Approved, please pay the invoice. $8,111.87", date(2026, 10, 29), 2_500
    )
    paving = calculate.approvals_in(
        "Approve payment of $26,500 to the paver?", date(2026, 10, 28), 2_500
    )
    assert paving == [{"date": "2026-10-28", "amount": 26_500.0}]
    assert calculate.one_per_bill(ask + yes + paving) == [
        {"date": "2026-10-28", "amount": 26_500.0},
        {"date": "2026-10-29", "amount": 8_111.87},
    ]
    # The same amount months apart is two bills.
    later = calculate.approvals_in("Please approve invoice $8,111.87", date(2027, 3, 1), 2_500)
    assert len(calculate.one_per_bill(ask + later)) == 2


def test_approvals_come_from_email_s_own_words_never_quoted_text_or_documents(db, treasurer):
    _budget_and_approval(db)
    db.add(
        InboundEmail(
            message_id="<b@x>",
            from_email="board@example.com",
            subject="Re: Approval",
            body="Thanks, looks fine.\n\nOn Mon, Oct 27, 2026 at 9:00 AM PM wrote:\n"
            "> Please approve invoice in the amount of $7,777.00 for paving.",
            sent_at=utcnow(),
            audience="board",
        )
    )
    db.commit()
    found = {a["amount"] for a in calculate.find_approvals(db, 2_500)}
    assert 11_000.0 in found  # the treasurer fixture's own ask
    assert 7_777.0 not in found  # only quoted in a reply
    assert 100_000.0 not in found  # the budget document's reserve line


def test_with_the_month_before_missing_unmatched_bank_payments_are_listed_not_raised():
    octo = _statement(10)
    octo["bank_items"] = [
        _item("operating", "check", 812.5, number="140"),  # likely written in September
        _item("operating", "debit", 8_333.0),  # the transfer to reserves: in the journal
    ]
    figures, flags = checks.review([_statement(8), octo], BUDGET, [], checks.Knobs())
    cross = figures["bank_against_books"]
    assert [i["amount"] for i in cross["unrecorded"]] == [812.5]
    assert cross["month_before_held"] is False and cross["month_before"] == "September 2026"
    flag = next(f for f in flags if f["id"] == "bank-unrecorded")
    assert flag["level"] == "info" and "September 2026 report is missing" in flag["title"]
    cash = sources._cash(figures, [flag])
    assert "$812.50, check 140" in cash.text and "September 2026 report is missing" in cash.text


def test_reserve_contribution_is_measured_by_transfers_for_the_months_held():
    year = [_statement(m) for m in (8, 10)]  # 8,333 moved in each; September missing
    figures, flags = checks.review(year, BUDGET, [], checks.Knobs())
    row = next(r for r in figures["budget_lines"] if r["kind"] == "reserve")
    assert row["ytd_actual"] == 16_666.0 and row["from"] == ["transfers to reserves"]
    assert figures["reserve_transfer_ytd"] == 16_666.0 and figures["reserve_months_held"] == 2
    assert figures["reserve_planned_held"] == round(round(100_000 / 12, 2) * 2, 2)
    assert "reserve-transfer" not in {f["id"] for f in flags}  # 8,333 a month is on plan
    short = [_statement(m, transfers=[]) for m in (8, 10)]
    figures, flags = checks.review(short, BUDGET, [], checks.Knobs())
    assert next(r for r in figures["budget_lines"] if r["kind"] == "reserve")["status"] == "behind"
    ids = [f["id"] for f in flags]
    assert "reserve-transfer" in ids and not any(i.startswith("behind-Reserve") for i in ids)
    text = sources._reserves(figures, []).text
    assert "in the 2 months of reports held, $0.00" in text


def test_arrears_show_total_unpaid_with_its_age_buckets_not_the_net_after_prepayments():
    figures, _ = checks.review([_statement(10)], BUDGET, [], checks.Knobs())
    read = sources._reserves(figures, [])
    assert "$25,000.00 unpaid, $15,000.00 of it over 90 days" in read.text
    assert "31 to 60" not in read.text  # the buckets are in the table only
    labels = [r[0] for r in read.table["rows"]]
    assert "Arrears unpaid in all" in labels and "Arrears over 90 days" in labels
    assert "Arrears owed in all" not in labels
    assert ["Paid ahead (not netted above)", "$8,000.00"] in read.table["rows"]


def test_older_calculations_are_worked_out_again_in_place(db, treasurer, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    _keep(db, "10/2026")
    model = FakeModel([_statement(10)])
    reports.run(db, model=model, background=False)
    first = calculate.for_latest(db, model=model)
    first.figures = {**first.figures, "version": 1, "stale": True}
    db.commit()
    again = calculate.for_latest(db, model=model)
    assert again.id == first.id
    assert again.figures["version"] == calculate.CALC_VERSION and "stale" not in again.figures


def test_an_approval_with_no_payment_seen_is_not_called_unpaid():
    approvals = [{"date": "2026-10-28", "amount": 26_500.0}]
    figures, flags = checks.review([_statement(10)], BUDGET, approvals, checks.Knobs())
    read = sources._payments(figures, [])
    assert "with no payment in the reports through October 2026" in read.text
    assert "not yet paid" not in read.text
    assert "(approved; not paid by October 2026)" in [r[1] for r in read.table["rows"]]


ARCHIVE = """==============================================================================
## [1113] Approval for payment - $ 26,500.00 - Paving

Date: 2026-10-28 15:39 UTC
From: Manager <pm@manager.example>

By replying to this email, please approve for payment invoice #7335 in the amount of
$26,500.00 for the roadway paving.

==============================================================================
## [1114] Re: Approval for payment - $ 26,500.00 - Paving

Date: 2026-10-28 11:41 UTC-04:00
From: Board <board@example.com>

Approved, thanks

On Wed, Oct 28, 2026 at 11:39 AM Manager <
pm@manager.example> wrote:
> please approve for payment invoice #7335 in the amount of $26,500.00

==============================================================================
## [1115] FW: E-Invoice

Date: 2026-10-29 14:16 UTC
From: Manager <pm@manager.example>

Please approve invoice #16196 in the amount of $8,111.87 for the tree work.
"""


def test_a_mail_archive_is_read_message_by_message_with_each_message_s_own_date():
    found = []
    for d, words in calculate.messages_in(ARCHIVE, None):
        found += calculate.approvals_in(words, d, 2_500)
    assert calculate.one_per_bill(found) == [
        {"date": "2026-10-28", "amount": 26_500.0},
        {"date": "2026-10-29", "amount": 8_111.87},
    ]
    # A forward keeps the message it passes on; a reply's quoted message is cut.
    fwd = "FYI\n\n---------- Forwarded message ---------\nFrom: PM\nDate: Oct 30, 2026\n" + (
        "Please approve the invoice for $5,000.00."
    )
    msgs = calculate.messages_in(fwd, date(2026, 11, 2))
    assert [d for d, _ in msgs] == [date(2026, 11, 2), date(2026, 10, 30)]
    assert any("$5,000.00" in w for _, w in msgs)


def test_the_archive_attached_to_board_email_holds_approvals(db, treasurer):
    from app.models import Document, DocumentChunk

    doc = _doc(db, "emails_through_11-25.txt", ARCHIVE, "finance.budgets")
    doc.source = "email"
    db.commit()
    assert db.scalars(select(DocumentChunk).where(DocumentChunk.document_id == doc.id)).first()
    found = calculate.find_approvals(db, 2_500)
    assert {(a["date"], a["amount"]) for a in found} >= {
        ("2026-10-28", 26_500.0),
        ("2026-10-29", 8_111.87),
    }
    assert isinstance(doc, Document)


def test_only_money_from_operating_counts_as_a_reserve_contribution():
    moves = [
        {"date": "2026-04-30", "amount": 330_400.0, "from_kind": "other", "to_kind": "reserve",
         "memo": "funds from prior manager"},
        {"date": "2026-04-30", "amount": 990.83, "from_kind": "other", "to_kind": "reserve",
         "memo": "interest"},
        {"date": "2026-04-01", "amount": 8_333.0, "from_kind": "operating", "to_kind": "reserve",
         "memo": "fund reserve"},
    ]  # fmt: skip
    figures, _ = checks.review([_statement(4, transfers=moves)], BUDGET, [], checks.Knobs())
    assert figures["reserve_transfer_ytd"] == 8_333.0


# --- Findings that look for their own explanation ---------------------------------------


class Explainer:
    """Answers the explanation step's one question with what it's given."""

    def __init__(self, results):
        self.results = results
        self.prompts: list[str] = []

    def ask(self, *, model, system, prompt, schema, pdfs=None, max_tokens=None, **how):
        assert system == explanations.SYSTEM
        self.prompts.append(prompt)
        results = self.results(prompt) if callable(self.results) else self.results
        return ModelReply({"results": results}, model=model, input_tokens=500, output_tokens=100)


def _passage_key(prompt: str, words: str) -> str:
    import re as _re

    for m in _re.finditer(r'<passage key="(p\d+)"[^>]*>\n(.*?)\n</passage>', prompt, _re.S):
        if words in m.group(2):
            return m.group(1)
    raise AssertionError(f"no passage holds {words!r}")


def test_a_finding_is_explained_only_by_a_quote_really_in_its_passage(db, make_user):
    make_user(Role.HOMEOWNER, "owner@example.com", "Pat Smithers")
    _doc(
        db,
        "Email: Pool pump",
        "Date: 2026-08-12\nFrom: pm@manager.example\nThe pool pump failed and was replaced on "
        "Aug 10 for $9,800.00, a one-off repair the board approved.",
        "finance.budgets",
        roles=(Role.BOARD,),
    )
    _doc(
        db,
        "Email: Collections",
        "Pat Smithers at 149-1402 (owner@example.com) agreed to a payment plan. The three "
        "largest balances are now on payment plans, per management.",
        "finance.budgets",
        roles=(Role.BOARD,),
    )
    pool = explanations.Finding(
        "over-Pool Expense",
        "Pool Expense is over its budget",
        "$17,543.32 spent against $5,000.00 budgeted.",
        ["pool", "pump"],
    )
    arrears = explanations.Finding("arrears", "Arrears over 90 days grew by $4,957.08", "",
                                   ["payment plan", "arrears"])  # fmt: skip

    def answer(prompt):
        return [
            {"finding": "over-Pool Expense", "status": "explained",
             "passage": _passage_key(prompt, "pool pump"),
             "quote": "a one-off repair the board approved", "reason": "a $9,800.00 pump repair"},
            {"finding": "arrears", "status": "partly",
             "passage": _passage_key(prompt, "payment plans"),
             "quote": "The three largest balances are now on payment plans",
             "reason": "the three largest balances are on payment plans"},
        ]  # fmt: skip

    model = Explainer(answer)
    found, _ = explanations.explain(
        db, Role.BOARD, [pool, arrears], model, "claude-test", now=utcnow()
    )
    assert found["over-Pool Expense"]["status"] == "explained"
    assert found["over-Pool Expense"]["source"].startswith("Email: Pool pump")
    assert found["arrears"]["reason"] == "the three largest balances are on payment plans"
    # The owner's name, unit and address never reached the model.
    for words in ("Smithers", "149-1402", "owner@example.com"):
        assert words not in model.prompts[0]

    # A quote that isn't in the passage, an amount the passage doesn't print, or a reason
    # naming someone the finding doesn't, explain nothing.
    bad = Explainer(
        lambda prompt: [
            {
                "finding": "over-Pool Expense",
                "status": "explained",
                "passage": _passage_key(prompt, "pool pump"),
                "quote": "the board loves the pool",
                "reason": "a repair",
            },
            {
                "finding": "arrears",
                "status": "explained",
                "passage": _passage_key(prompt, "payment plans"),
                "quote": "The three largest balances are now on payment plans",
                "reason": "Smithers and Jones are on payment plans",
            },
        ]  # fmt: skip
    )
    found, _ = explanations.explain(db, Role.BOARD, [pool, arrears], bad, "m", now=utcnow())
    assert found == {}
    wrong_amount = Explainer(
        lambda prompt: [
            {
                "finding": "over-Pool Expense",
                "status": "explained",
                "passage": _passage_key(prompt, "pool pump"),
                "quote": "a one-off repair the board approved",
                "reason": "a $12,000.00 repair",
            }
        ]  # fmt: skip
    )
    assert explanations.explain(db, Role.BOARD, [pool], wrong_amount, "m", now=utcnow())[0] == {}


def test_management_s_search_never_reaches_board_only_documents(db, make_user):
    _doc(db, "Board only", "The pool pump repair was a one-off.", "finance.budgets",
         roles=(Role.BOARD,))  # fmt: skip
    f = explanations.Finding("over-Pool Expense", "Pool Expense is over", "", ["pool", "pump"])
    assert explanations.passages_for(db, Role.MANAGEMENT, f, utcnow() - timedelta(days=120)) == []
    assert explanations.passages_for(db, Role.BOARD, f, utcnow() - timedelta(days=120))


def test_an_explained_finding_reads_as_fyi_with_its_source():
    flags = [
        {"id": "over-Pool Expense", "level": "now", "title": "Pool Expense is over its budget",
         "detail": "$17,543.32 spent."},
        {"id": "arrears", "level": "ask", "title": "Arrears over 90 days grew", "detail": ""},
    ]  # fmt: skip
    found = {
        "over-Pool Expense": {"status": "explained", "reason": "a pump repair",
                              "source": "Email: Pool pump, Aug 12"},
        "arrears": {"status": "partly", "reason": "some are on payment plans",
                    "source": "Email: Collections, Nov 5"},
    }  # fmt: skip
    shown = sources.with_explanations(flags, found)
    assert [f["id"] for f in shown] == ["arrears", "over-Pool Expense"]
    text = sources._findings_text(shown)
    assert (
        "(FYI) Pool Expense is over its budget. Explained: a pump repair (Email: Pool pump" in text
    )
    assert "Partly explained: some are on payment plans (Email: Collections, Nov 5)" in text


def test_the_finance_review_asks_for_explanations_once_and_keeps_them(db, treasurer, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    _keep(db, "10/2026")
    model = FakeModel([_statement(10)])
    reports.run(db, model=model, background=False)
    review = calculate.for_latest(db, model=model)
    review.figures = {**review.figures, "flags": [
        {"id": "over-Insurance", "level": "now", "title": "Insurance is over its budget",
         "detail": ""}]}  # fmt: skip
    db.commit()
    _doc(db, "Email: Insurance", "The insurance renewal came in high this year.",
         "finance.budgets", roles=(Role.BOARD,))  # fmt: skip
    asker = Explainer(
        lambda prompt: [
            {
                "finding": "over-Insurance",
                "status": "explained",
                "passage": _passage_key(prompt, "renewal"),
                "quote": "The insurance renewal came in high this year",
                "reason": "a high renewal",
            }
        ]  # fmt: skip
    )
    found = calculate.explanations(db, review, model=asker)
    assert found["over-Insurance"]["reason"] == "a high renewal"
    assert calculate.explanations(db, review, model=asker) == found
    assert len(asker.prompts) == 1
    reads = {r.key: r for r in sources.reads(db, [sources.BUDGET, sources.EXPLAIN], model=asker)}
    assert sources.EXPLAIN not in reads
    assert "Explained: a high renewal" in reads[sources.BUDGET].text


def test_runway_counts_what_comes_in_each_month():
    approvals = [{"date": "2026-10-28", "amount": 34_000.0}]
    figures, flags = checks.review([_statement(10)], BUDGET, approvals, checks.Knobs())
    # 50,000 less 34,000 leaves 16,000; income (40,000) covers spending (30,000).
    assert figures["runway_months"] is None and figures["cushion_months"] == 0.5
    assert "runway" not in {f["id"] for f in flags if f["level"] != "info"}
    text = sources._cash(figures, []).text
    assert "income covers spending on average" in text
    figures, flags = checks.review(
        [_statement(10, income=10_000.0)], BUDGET, [{"date": "2026-10-28", "amount": 45_000.0}],
        checks.Knobs(),
    )  # fmt: skip
    assert figures["runway_months"] == 0.2
    assert any(f["id"] == "runway" and f["level"] == "now" for f in flags)
    figures, flags = checks.review(
        [_statement(10)], BUDGET, [{"date": "2026-10-28", "amount": 60_000.0}], checks.Knobs()
    )
    flag = next(f for f in flags if f["id"] == "runway")
    assert flag["level"] == "now" and "more than the operating cash" in flag["title"]


def test_owners_paying_ahead_isnt_spending_outside_the_budget():
    lines = _statement(10)["lines"] + [
        {"name": "PREPAID RENT", "kind": "income", "month_actual": 0.0, "ytd_actual": 8_000.0,
         "month_budget": None, "ytd_budget": None, "annual_budget": None, "found": True},
        {"name": "OWNER CREDITS", "kind": "income", "month_actual": 0.0, "ytd_actual": -8_000.0,
         "month_budget": None, "ytd_budget": None, "annual_budget": None, "found": True},
        {"name": "ENGINEER", "kind": "expense", "month_actual": 0.0, "ytd_actual": 2_175.0,
         "month_budget": None, "ytd_budget": None, "annual_budget": None, "found": True},
    ]  # fmt: skip
    figures, flags = checks.review([_statement(10, lines=lines)], BUDGET, [], checks.Knobs())
    assert [u["name"] for u in figures["unmapped"]] == ["ENGINEER"]
    assert {u["name"] for u in figures["unmapped_prepayments"]} == {"PREPAID RENT", "OWNER CREDITS"}


def test_a_debit_booked_as_a_journal_entry_is_recorded():
    octo = _statement(10)
    octo["journal_debits"] = [
        {"date": "2026-10-02", "amount": 2_916.67, "category": "MANAGEMENT", "memo": "fee",
         "kind": "operating"}
    ]  # fmt: skip
    octo["bank_items"] = [
        _item("operating", "debit", 2_916.67),  # the management fee, by journal entry
        _item("operating", "debit", 66.0),  # in no register and no journal
    ]
    sept = _statement(9)
    figures, flags = checks.review([sept, octo], BUDGET, [], checks.Knobs())
    assert [i["amount"] for i in figures["bank_against_books"]["unrecorded"]] == [66.0]
    assert next(f for f in flags if f["id"] == "bank-unrecorded")["level"] == "ask"


def test_a_month_that_arrives_late_is_worked_into_the_figures(db, treasurer, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    _keep(db, "10/2026")
    model = FakeModel([_statement(8), _statement(10)])
    reports.run(db, model=model, background=False)
    first = calculate.for_latest(db, model=model)
    assert first.figures["reports_this_year"] == ["2026-10-31"]
    _keep(db, "08/2026")
    reports.run(db, model=model, background=False)
    again = calculate.for_latest(db, model=model)
    assert again.id == first.id and again.period_end == first.period_end
    assert again.figures["reports_this_year"] == ["2026-08-31", "2026-10-31"]
    assert calculate.for_latest(db, model=model).figures == again.figures


def test_a_report_the_inbox_read_already_vouched_for_is_kept(db, treasurer, inbox_on):
    """As when a manager's report reaches the inbox through a board member's auto-forward:
    its own headers don't prove the sender, but the inbox read checked its ARC chain (or a
    board member accepted it) and kept it, and the finance review takes that word."""
    from app.models import InboundEmail

    raw = _message("treasurer@example.com", _pdf(), auth=False, mid="<fwd@x>")
    assert intake.scan(db, mailbox=FakeMailbox([raw])) == 0  # unproven, and not kept
    db.query(FinanceScan).delete()
    db.add(InboundEmail(message_id="<fwd@x>", from_email="treasurer@example.com"))
    db.commit()
    assert intake.scan(db, mailbox=FakeMailbox([raw])) == 1


def test_the_review_runs_once_more_when_the_month_before_arrives_late(db):
    october = FinanceReport(filename="o.pdf", sha256="o", data=b"", size=0, statement={},
                            status="read", period_end=date(2026, 10, 31))  # fmt: skip
    db.add(october)
    db.commit()
    first = sched._report_slot(db, {"report": "financial"})
    september = FinanceReport(filename="s.pdf", sha256="s", data=b"", size=0, statement={},
                              status="read", period_end=date(2026, 9, 30),
                              received_at=utcnow() + timedelta(minutes=5))  # fmt: skip
    db.add(september)
    db.commit()
    second = sched._report_slot(db, {"report": "financial"})
    assert first.key != second.key and second.key.startswith(first.key)
    assert sched._report_slot(db, {"report": "financial"}).key == second.key  # only once


def test_a_report_from_someone_not_on_the_people_page_counts_once_the_inbox_kept_it(
    db, treasurer, inbox_on
):
    """As when the manager's assistant replies to the treasurer with the missing month:
    they aren't on the People page, but a board member is on the email and the inbox read
    kept it, so the finance review takes the report. Mail the read didn't keep doesn't."""
    from app.models import InboundEmail

    raw = _message("assistant@manager.example", _pdf(), mid="<reply@x>")
    assert intake.scan(db, mailbox=FakeMailbox([raw])) == 0
    db.query(FinanceScan).delete()
    db.add(InboundEmail(message_id="<reply@x>", from_email="assistant@manager.example"))
    db.commit()
    assert intake.scan(db, mailbox=FakeMailbox([raw])) == 1


def test_account_codes_in_a_finding_stay_and_phone_numbers_go():
    """The cash finding names accounts by their codes, which look a little like phone
    numbers; only a run long enough to be one is cut."""
    text = wr.clean("Five accounts (1050-0000, 1050-0018, 1060-0132) have no statement; "
                    "call 914-963-7400 about check 143.", 300)  # fmt: skip
    assert "(1050-0000, 1050-0018, 1060-0132)" in text and "914" not in text
    assert "check 143" in text


def test_a_reconciliation_in_the_bank_s_words_counts_for_its_account():
    """The books call it 1050-0000 - CASH OPERATING and the bank's reconciliation calls
    it HUNTERS RUN HOA - OPERATING: with other operating accounts beside it, the
    reconciliation still belongs to it, by its words or its book balance."""
    accounts = [
        {"name": "1050-0000 - CASH OPERATING", "kind": "operating", "book_balance": 24_055.39},
        {"name": "1050-0018 - CHASE BANK - CHECKING", "kind": "operating", "book_balance": 460.83},
        {
            "name": "1060-0132 - CASH RESERVE AXOS BANK",
            "kind": "reserve",
            "book_balance": 399_237.7,
        },
    ]
    rec = {
        "account": "HUNTERS RUN HOA - OPERATING",
        "kind": "operating",
        "as_of": "2026-11-30",
        "bank_balance": 25_816.08,
        "outstanding_checks": 1_760.69,
        "other_items": 0.0,
        "reconciled_bank_balance": 24_055.39,
        "book_balance": 24_055.39,
        "difference": 0.0,
    }
    for r in (rec, {**rec, "account": "8996417"}):  # by its words, then by its balance
        figures, flags = checks.review(
            [_statement(11, accounts=accounts, recs=[r])], BUDGET, [], checks.Knobs()
        )
        by_name = {c["name"]: c["reconciled"] for c in figures["cash"]}
        assert by_name["1050-0000 - CASH OPERATING"] is True
        assert by_name["1050-0018 - CHASE BANK - CHECKING"] is False
        norec = next(f for f in flags if f["id"] == "norec")
        assert "CASH OPERATING" not in norec["detail"] and "CHASE" in norec["detail"]


def _budget_like_novembers(capital_kind="capital", totals=None):
    """The 2026 column of the adopted budget: $346,511 of operating spending, a $125,000
    reserve contribution, and $40,000 of capital projects funded from reserves."""
    lines = [
        {"name": "Grounds Contract", "kind": "expense", "annual": 246_511.0},
        {"name": "Insurance", "kind": "expense", "annual": 100_000.0},
        {"name": "Contribution to Reserve Fund", "kind": "reserve", "annual": 125_000.0},
        {"name": "Chase covers and chimney caps", "kind": capital_kind, "annual": 30_000.0},
        {"name": "Playground next to tennis court", "kind": capital_kind, "annual": 10_000.0},
    ]
    return {
        "year": 2026,
        "title": "2027 Final Budget",
        "lines": [{**ln, "section": "", "found": True} for ln in lines],
        "map": {
            "CONTRACT LANDSCAPING": "Grounds Contract",
            "INSURANCE": "Insurance",
            "RESERVE FUND CONTRIBUTION": "Contribution to Reserve Fund",
        },
        "totals": totals or {},
    }


def _novembers_lines():
    def line(name, annual):
        return {"name": name, "kind": "expense", "ytd_actual": 0.0, "annual_budget": annual}

    return [
        line("CONTRACT LANDSCAPING", 246_511.0),
        line("INSURANCE", 100_000.0),
        line("RESERVE FUND CONTRIBUTION", 125_000.0),
    ]


def test_the_managers_budget_is_compared_like_for_like_with_the_adopted_one():
    """The manager's $471,511 counts the reserve contribution as an expense; the adopted
    budget's operating spending is $346,511, and its capital projects are paid from
    reserves. Read like for like, they agree."""
    st = _statement(11, lines=_novembers_lines())
    figures, flags = checks.review([st], _budget_like_novembers(), [], checks.Knobs())
    assert figures["budget_compare"]["adopted"]["operating"] == 346_511.0
    assert figures["budget_compare"]["theirs_reserve"] == 125_000.0
    assert not [f for f in flags if f["id"] in ("their-budget", "budget-read")]


def test_a_budget_read_that_doesnt_add_up_to_its_printed_totals_is_said():
    """If capital projects are read as operating spending, the lines total $386,511 while
    the budget prints $471,511 of total expenses with a $125,000 reserve contribution:
    the review says its reading is off rather than blaming the manager."""
    budget = _budget_like_novembers(
        capital_kind="expense", totals={"total_expenses": 471_511.0, "reserve": 125_000.0}
    )
    st = _statement(11, lines=_novembers_lines())
    _, flags = checks.review([st], budget, [], checks.Knobs())
    ids = {f["id"]: f for f in flags}
    assert "their-budget" not in ids
    assert (
        "$386,511.00" in ids["budget-read"]["detail"]
        and "$346,511.00" in ids["budget-read"]["detail"]
    )


def test_a_manager_budget_that_really_differs_is_asked_about_in_like_terms():
    lines = _novembers_lines()
    lines[0]["annual_budget"] = 296_511.0  # $50,000 more for grounds than adopted
    _, flags = checks.review(
        [_statement(11, lines=lines)], _budget_like_novembers(), [], checks.Knobs()
    )
    flag = next(f for f in flags if f["id"] == "their-budget")
    assert "$396,511.00 for operating spending" in flag["detail"]
    assert "$346,511.00" in flag["detail"] and "$125,000.00 of it the reserve" in flag["detail"]


class _BudgetReader:
    """Reads the budget: empty the first `empty` times, then the test budget's lines."""

    def __init__(self, empty: int):
        self.empty, self.calls = empty, 0

    def ask(self, *, model, system, prompt, schema, pdfs=None, max_tokens=None, **how):
        self.calls += 1
        lines = (
            []
            if self.calls <= self.empty
            else [{k: v for k, v in b.items() if k != "found"} for b in BUDGET["lines"]]
        )
        return ModelReply({"lines": lines, "map": [], "totals": {}}, model=model)


def test_an_empty_budget_reading_is_tried_again_then_said_not_skipped(db, monkeypatch):
    text = "\n".join(f"{b['name']} {b['annual']:,.2f}" for b in BUDGET["lines"])
    monkeypatch.setattr(calculate, "adopted_budget", lambda db: ("2027 Final Budget", text))
    latest = _statement(11)
    latest["lines"] = [{"name": "INSURANCE", "kind": "expense", "ytd_actual": 1.0}]

    once = _BudgetReader(empty=1)
    budget, _ = calculate.map_budget(db, latest, 2026, once)
    assert once.calls == 2 and budget["lines"] and not budget.get("unread")

    never = _BudgetReader(empty=5)
    budget, _ = calculate.map_budget(db, latest, 2026, never)
    assert never.calls == 2 and budget["unread"] and budget["title"] == "2027 Final Budget"
    figures, flags = checks.review([_statement(11)], budget, [], checks.Knobs())
    flag = next(f for f in flags if f["id"] == "budget-read")
    assert "couldn't read the adopted budget" in flag["title"] and figures["budget_unread"]
    assert not any(f["id"] == "their-budget" for f in flags)


# --- Arrears by unit -----------------------------------------------------------------------

UNIT_PAGE = (
    "Unit OwnerCode Status Name Total Unpaid\nCharges\n0 - 30\ndays\n31 - 60\ndays\n"
    "Over 90\ndays\n149 - EXAMPLE HOMEOWNERS ASSOCIATION\n"
    "001-0101\nt0000001 Current ALICE EXAMPLE 0.00 0.00 0.00 0.00 0.00 -100.00 -100.00\n"
    "001-0205\nt0000002 Current BOB SAMPLE &\nCAROL SAMPLE\n"
    "900.00 300.00 300.00 300.00 0.00 0.00 900.00\n"
    "001-1207\nt0000003 Current DAN PLACEHOLDER 5,300.00 300.00 300.00 300.00 4,400.00 0.00 "
    "5,300.00\n"
    "Total 149 - EXAMPLE HOMEOWNERS ASSOCIATION $6,200.00 $600.00 $600.00 $600.00 $4,400.00 "
    "$-100.00 $6,100.00\nAged Receivables Report Detail by Owner\nPage : 1"
)
CHARGE_PAGE = (
    "Aged Receivables Report\nDetail by Charge Code\n826 - Example Association\n"
    "503 \nt1 \nERIN EXAMPLE\nN/A\nlate \n50.00\n0.00\n50.00\n0.00\n0.00\n0.00\n"
    "Total\n65.00\n15.00\n50.00\n0.00\n0.00\n0.00\n65.00\n"
    "Total 826 \n65.00\n15.00\n50.00\n0.00\n0.00\n0.00\n65.00\nPage : 3"
)


def test_each_unit_is_read_off_the_owner_pages_by_number_with_no_name():
    rows = pdfs.unit_rows([UNIT_PAGE], [1])
    assert [r["unit"] for r in rows] == ["101", "205", "1207"]
    assert rows[1]["unpaid"] == 900.0 and rows[2]["over_90"] == 4_400.0
    assert rows[0]["prepaid"] == -100.0
    assert not any("SAMPLE" in str(v) or "EXAMPLE" in str(v) for r in rows for v in r.values())
    # A unit with a line per charge is read from its own total.
    assert pdfs.unit_rows([CHARGE_PAGE], [1]) == [
        {
            "unit": "503", "unpaid": 65.0, "days_0_30": 15.0, "days_31_60": 50.0,
            "days_61_90": 0.0, "over_90": 0.0, "prepaid": 0.0, "balance": 65.0,
        }
    ]  # fmt: skip
    assert pdfs.unit_rows(["A letter with no units in it."], [1]) == []


LEDGER_PAGE = (
    "FOR PERIOD ENDING 11/30/2026\nEXAMPLE HOMEOWNERS ASSOCIATION\n"
    "Association Collections and Charges\nCLOSING\nBALANCE\nPAYMENTS\nRECEIVED\n"
    "UNIT ID TENANT DATE\n"
    "001-0101 Current 0.00 0.00 657.20\n657.20 0.00\n-100.10 0.00 -100.10 0.00\n"
    "001-0103 Current 0.00 0.00 657.20\n657.20 0.00\n657.20 0.00 657.20 0.00\n"
    "001-1207 Current 0.00 350.00 50.00 0.00 400.00\n4,900.00 300.00\n0.00 5,200.00\n"
    "0.00 4,950.00 350.00 5,300.00\n"
)


def test_units_are_read_off_the_aging_pages_and_not_a_ledger_beside_them():
    # A collections ledger is also an owner page, with the same units and other figures.
    rows = pdfs.unit_rows([UNIT_PAGE, LEDGER_PAGE], [1, 2])
    assert [r["unit"] for r in rows] == ["101", "205", "1207"]
    assert rows[2]["unpaid"] == 5_300.0 and rows[2]["over_90"] == 4_400.0
    assert sum(r["unpaid"] for r in rows) == 6_200.0
    # Read in the other order, the aging's own reading still wins.
    rows = pdfs.unit_rows([LEDGER_PAGE, UNIT_PAGE], [1, 2])
    assert {r["unit"]: r["unpaid"] for r in rows} == {"101": 0.0, "205": 900.0, "1207": 5_300.0}


def test_a_report_held_from_an_older_unit_reader_is_read_again(db, monkeypatch):
    from app.models import FinanceReport

    monkeypatch.setattr(pdfs, "page_texts", lambda data: [UNIT_PAGE, LEDGER_PAGE])
    monkeypatch.setattr(pdfs, "owner_pages", lambda texts: [1, 2])
    old = {"units": [{"unit": "103", "unpaid": 657.2}], "units_version": 1}
    report = FinanceReport(data=b"%PDF", statement=old)
    [s] = reports.with_units(db, [(report, old)])
    assert [r["unit"] for r in s["units"]] == ["101", "205", "1207"]
    assert s["units_version"] == pdfs.UNITS_VERSION and report.statement == s
    # Read once, it is kept.
    monkeypatch.setattr(pdfs, "page_texts", lambda data: (_ for _ in ()).throw(AssertionError))
    assert reports.with_units(db, [(report, s)]) == [s]


def _units(month, rows, unpaid=None):
    s = _statement(month)
    s["units"] = [
        {"unit": u, "unpaid": owed, "days_0_30": 0.0, "days_31_60": behind, "days_61_90": 0.0,
         "over_90": over, "prepaid": 0.0, "balance": owed}
        for u, owed, behind, over in rows
    ]  # fmt: skip
    s["receivables"] = {"total_unpaid": unpaid if unpaid is not None else sum(r[1] for r in rows)}
    return s


def test_units_the_board_knows_are_followed_and_any_other_falling_behind_is_raised():
    sep = _units(9, [("205", 2_000.0, 300.0, 1_500.0), ("301", 900.0, 300.0, 0.0),
                     ("410", 600.0, 50.0, 0.0), ("512", 300.0, 0.0, 0.0)])  # fmt: skip
    # Any unit owing more than 30 days is raised; one missed payment (0 to 30) isn't, nor
    # a few dollars past 30 days.
    _, flags = checks.unit_arrears([sep], frozenset(), checks.Knobs())
    assert [f["id"] for f in flags] == ["unit-205", "unit-301"]
    assert flags[0]["subjects"] == ["unit:205"]
    assert flags[1]["title"] == "Unit 301 is $300.00 more than 30 days overdue"
    octo = _units(10, [("205", 2_700.0, 300.0, 2_100.0), ("301", 400.0, 0.0, 0.0),
                       ("410", 650.0, 80.0, 0.0), ("512", 1_000.0, 700.0, 0.0)])  # fmt: skip
    rows, flags = checks.unit_arrears([sep, octo], frozenset({"205", "301"}), checks.Knobs())
    by = {f["id"]: f for f in flags}
    # Known units: whichever way they moved.
    assert by["unit-205"]["title"].startswith("Unit 205 owes more than last report: $2,700.00")
    assert by["unit-301"]["title"].startswith("Unit 301 paid down its balance: $400.00 owed")
    # Others: one now two or more payments behind.
    assert by["unit-512"]["level"] == "ask" and "fell further behind" in by["unit-512"]["title"]
    assert "unit-410" not in by  # $80 past 30 days is under the floor
    assert {r["unit"]: r["watched"] for r in rows} == {"205": True, "301": True, "512": False}
    # A known unit that pays off is still news.
    nov = _units(11, [("205", 2_700.0, 300.0, 2_100.0)])
    _, flags = checks.unit_arrears([octo, nov], frozenset({"301"}), checks.Knobs())
    assert "Unit 301 has paid off what it owed ($400.00 last report)" in [f["title"] for f in flags]


def test_units_that_dont_add_up_to_the_reports_total_are_not_named():
    s = _units(10, [("205", 2_000.0, 300.0, 1_500.0)], unpaid=9_000.0)
    rows, flags = checks.unit_arrears([s], frozenset({"205"}), checks.Knobs())
    assert rows == [] and [f["id"] for f in flags] == ["units-unread"]


def test_arrears_by_unit_is_its_own_read_with_the_known_units_first():
    sep = _units(9, [("205", 2_000.0, 300.0, 1_500.0)])
    octo = _units(10, [("205", 2_500.0, 300.0, 2_000.0), ("512", 1_000.0, 700.0, 0.0)])
    figures, flags = checks.review([sep, octo], BUDGET, [], checks.Knobs(), frozenset({"205"}))
    read = sources._units(figures, sources._flags_for(sources.UNITS, flags))
    assert [f["id"] for f in read.findings] == ["unit-205", "unit-512"]  # 512: new and behind
    assert read.table["rows"] == [
        ["205", "$2,500.00", "$2,000.00", "$2,000.00"],
        ["512 (new)", "$1,000.00", "$0.00", ""],
    ]
    assert "already knows about" in read.text and "never owners' names" in read.text
    assert not sources._flags_for(sources.RESERVES, [f for f in flags if f["id"] == "unit-205"])
    assert sources.UNITS in reads.READS and sources.UNITS in reads.BOARD_ONLY
