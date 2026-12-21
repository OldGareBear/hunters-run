"""The monthly finance review: management's report in, the treasurer's email out."""

from __future__ import annotations

from datetime import date, timedelta
from email.message import EmailMessage as Mime

import pytest
from fpdf import FPDF
from sqlalchemy import select

from app.config import get_settings
from app.db import utcnow
from app.models import FinanceReport, FinanceReview, FinanceScan, InboundEmail
from app.permissions import Role
from app.services import offices
from app.services.finances import assistant, checks, extract, intake, pdfs, review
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
    assert any(f["id"] == "over-Insurance" and f["level"] == "now" for f in flags)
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
    assert ids["norec-CASH RESERVE"]["level"] == "ask"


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
        [_statement(10, payments=pay)], BUDGET, approvals, checks.Knobs(threshold=2_000)
    )
    by_payee = {p["payee"]: p["approval"] for p in figures["payments_over"]}
    assert by_payee == {"ENERGY PAVING": "2026-10-15", "BIG ROOFING": ""}
    assert any(f["id"] == "approvals" and "BIG ROOFING" in f["detail"] for f in flags)
    assert figures["approved_not_paid"] == [{"date": "2026-10-28", "amount": 26_500.0}]
    # 50,000 less 26,500 owed, against an average month of 30,000.
    assert figures["runway_months"] == 0.8
    assert any(f["id"] == "runway" and f["level"] == "now" for f in flags)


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


def test_a_take_cant_state_an_amount_the_figures_dont_hold():
    figures, flags = checks.review([_statement(10)], BUDGET, [], checks.Knobs())
    take = assistant.clean_take(
        {
            "headline": "Cash is $50,000.00. Insurance is $99,999.99 over.",
            "take": "Fine.",
            "why": [],
            "questions": [],
        },
        figures,
        flags,
    )
    assert take["headline"] == "Cash is $50,000.00."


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


# --- End to end ---------------------------------------------------------------------------


class FakeModel:
    def __init__(self, statements: list[dict]):
        self.statements = list(statements)
        self.calls: list[dict] = []

    def ask(self, *, model, system, prompt, schema, pdfs=None, max_tokens=None):
        self.calls.append({"system": system, "prompt": prompt, "pdfs": pdfs or []})
        if system == extract.SYSTEM_PROMPT:
            data = self.statements.pop(0)
        elif system.startswith(assistant.BUDGET_PROMPT[:40]):
            data = {
                "lines": [{k: v for k, v in b.items() if k != "found"} for b in BUDGET["lines"]],
                "map": [{"report_line": r, "budget_line": b} for r, b in BUDGET["map"].items()],
            }
        else:
            data = {
                "headline": "October is mostly on track, but insurance is over budget.",
                "take": "Operating cash is $50,000.00.",
                "why": [{"id": "over-Insurance", "why": "Installments."}],
                "questions": ["Could you confirm the insurance installments for the year?"],
            }
        return ModelReply(data, model=model, input_tokens=10_000, output_tokens=2_000)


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


def test_reports_are_read_then_the_newest_month_is_emailed_to_the_treasurer_once(
    db, treasurer, outbox, monkeypatch
):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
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
    for m in ("08/2026", "10/2026"):
        _keep(db, m)
    model = FakeModel([_statement(8), _statement(10)])
    review.run(db, model=model, background=False)  # reads August; October still waits
    assert db.scalar(select(FinanceReview)) is None
    review.run(db, model=model, background=False)  # reads October, then reviews
    rv = db.scalar(select(FinanceReview))
    assert rv.period_end == date(2026, 10, 31) and rv.sent_to == "treasurer@example.com"
    assert "October 2026 finances" in rv.subject and "need" in rv.subject
    # The owner page never reached the model.
    first = model.calls[0]
    assert OWNER not in first["prompt"] and OWNER not in "\n".join(
        pdfs.page_texts(first["pdfs"][0])
    )
    from app.email.outbox import deliver_pending

    deliver_pending(db)
    mail = [m for m in outbox if "finances" in m.subject]
    assert [m.to for m in mail] == ["treasurer@example.com"]
    assert "Insurance is over its budget" in mail[0].text and "Could you confirm" in mail[0].text
    assert OWNER not in mail[0].text and OWNER not in mail[0].html
    review.run(db, model=model, background=False)
    deliver_pending(db)
    assert len([m for m in outbox if "finances" in m.subject]) == 1


def test_with_nobody_in_the_office_it_waits_for_a_treasurer(db, make_user, outbox, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    make_user(Role.ADMIN, "admin@example.com")
    board = make_user(Role.BOARD, "board@example.com")
    _keep(db, "10/2026")
    model = FakeModel([_statement(10)])
    review.run(db, model=model, background=False)
    assert db.scalar(select(FinanceReview)).sent_to in (None, "")
    board.offices = ["treasurer"]
    db.commit()
    review.run(db, model=model, background=False)
    assert db.scalar(select(FinanceReview)).sent_to == "board@example.com"


def test_an_old_report_is_reviewed_but_not_emailed(db, treasurer, monkeypatch):
    monkeypatch.setattr(get_settings(), "inbox_address", "")
    r = _keep(db, "10/2026")
    r.received_at = utcnow() - timedelta(days=60)
    db.commit()
    review.run(db, model=FakeModel([_statement(10)]), background=False)
    assert db.scalar(select(FinanceReview)).sent_at is None


def test_turned_off_it_does_nothing(db, treasurer, monkeypatch):
    monkeypatch.setattr(get_settings(), "finance_review_enabled", False)
    _keep(db, "10/2026")
    assert review.run(db, model=FakeModel([]), background=False) == "off"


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
