"""Reading guides: how the portal reads an HOA's adopted budget, drafted once by the
stronger model, checked by code against the document, edited and confirmed by the board,
and read by the monthly finance review in place of the document. A made-up community's
budget throughout."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import AuditLog, ReadingGuide
from app.permissions import Role
from app.services import reading_guides as svc
from app.services import setup
from app.services.finances import calculate, checks
from app.services.weekly_review import ModelReply
from app.usecases import reading_guides as rg
from app.usecases.base import Actor, NotAllowed, NotFound, UseCaseError
from tests.test_finances import _statement
from tests.test_head_starts import _doc

TEXT = """Maple Court HOA Adopted Budget
                           Approved Budget 2026   Final Budget 2027
INCOME
Common Charges                 120,000.00         124,800.00
Late Fees                          500.00             500.00
Total Income                   120,500.00         125,300.00
OPERATING EXPENSES
Landscaping                     40,000.00          41,600.00
Gas & Electric                   9,000.00           9,360.00
Insurance                       21,500.00          22,360.00
Total Operating Expenses        70,500.00          73,320.00
Reserve Contribution            50,000.00          52,000.00
Total Expenses                 120,500.00         125,320.00
CAPITAL IMPROVEMENTS (funded from reserves; not part of operating expenses above)
Paving                          30,000.00               0.00
Total Capital Improvements      30,000.00               0.00
"""
A, B = "Approved Budget 2026", "Final Budget 2027"


def _amts(a, b):
    return [{"column": A, "amount": a}, {"column": B, "amount": b}]


def _line(name, section, kind, a, b):
    return {"name": name, "section": section, "kind": kind, "amounts": _amts(a, b),
            "page": 1, "row": f"{name} {a:,.2f} {b:,.2f}"}  # fmt: skip


def _total(name, kind, a, b, section=""):
    return {"name": name, "kind": kind, "section": section, "amounts": _amts(a, b), "page": 1}


DRAFT = {
    "columns": [
        {"heading": A, "year": 2026, "role": "budget"},
        {"heading": B, "year": 2027, "role": "budget"},
    ],
    "lines": [
        _line("Common Charges", "Income", "income", 120_000, 124_800),
        _line("Late Fees", "Income", "income", 500, 500),
        _line("Landscaping", "Operating Expenses", "expense", 40_000, 41_600),
        _line("Gas & Electric", "Operating Expenses", "expense", 9_000, 9_360),
        _line("Insurance", "Operating Expenses", "expense", 21_500, 22_360),
        _line("Reserve Contribution", "Operating Expenses", "reserve", 50_000, 52_000),
        _line("Paving", "Capital Improvements", "capital", 30_000, 0),
    ],
    "totals": [
        _total("Total Income", "income", 120_500, 125_300),
        _total("Total Operating Expenses", "expense", 70_500, 73_320),
        _total("Total Expenses", "total_expenses", 120_500, 125_320),
        _total("Total Capital Improvements", "capital", 30_000, 0),
    ],
    "notes": ["Capital improvements are paid from reserves, not operating expenses."],
}


class Drafter:
    """The stronger model, drafting a guide."""

    def __init__(self, data=None):
        self.data, self.calls = data or DRAFT, []

    def ask(self, *, model, system, prompt, schema, pdfs=None, max_tokens=None):
        self.calls.append({"model": model, "system": system, "prompt": prompt})
        return ModelReply(self.data, model=model, input_tokens=5_000, output_tokens=3_000)


@pytest.fixture
def board(make_user):
    return Actor(make_user(Role.BOARD, "treasurer@example.com", "Pat Treasurer"), "1.2.3.4")


@pytest.fixture
def budget_doc(db):
    return _doc(db, "Maple Court 2027 Budget", TEXT, "finance.budgets")


def _drafted(db, board, budget_doc, data=None) -> ReadingGuide:
    done = rg.draft(db, board, budget_doc.id, start=lambda *a, **k: True)
    svc.run_draft(db, done.id, model=Drafter(data))
    return db.get(ReadingGuide, done.id)


def test_a_drafted_guide_is_checked_and_read_only_once_confirmed(db, board, budget_doc):
    drafter = Drafter()
    done = rg.draft(db, board, budget_doc.id, start=lambda *a, **k: True)
    svc.run_draft(db, done.id, model=drafter)
    guide = db.get(ReadingGuide, done.id)
    assert drafter.calls[0]["model"] == "claude-opus-5-5"  # the stronger model drafts it
    assert "Maple Court HOA Adopted Budget" in drafter.calls[0]["prompt"]
    assert guide.status == svc.DRAFT and guide.problems == [] and guide.version == 1
    assert svc.budget_for(db, 2026) is None  # nothing reads a draft

    rg.confirm(db, board, guide.id)
    b2026, b2027 = svc.budget_for(db, 2026), svc.budget_for(db, 2027)
    assert b2026["column"] == A and b2027["column"] == B
    lines = {ln["name"]: ln for ln in b2026["lines"]}
    assert lines["Paving"]["kind"] == "capital" and lines["Paving"]["annual"] == 30_000
    assert lines["Reserve Contribution"]["kind"] == "reserve"
    assert b2026["totals"] == {
        "income": 120_500,
        "operating": 70_500,
        "total_expenses": 120_500,
        "capital": 30_000,
    }
    assert svc.budget_for(db, 2028) is None
    actions = db.scalars(select(AuditLog.action).where(AuditLog.target_type == "reading_guide"))
    assert set(actions) == {"reading_guide.draft", "reading_guide.confirm"}


def test_a_figure_not_printed_or_lines_that_dont_add_up_are_problems(db, board, budget_doc):
    data = {
        **DRAFT,
        "columns": [{"heading": A, "year": None, "role": "budget"}, DRAFT["columns"][1]],
        "lines": [
            _line("Common Charges", "Income", "income", 120_000, 124_800),
            _line("Late Fees", "Income", "income", 550, 500),  # misread
            *DRAFT["lines"][2:],
        ],
    }
    guide = _drafted(db, board, budget_doc, data)
    texts = [p["text"] for p in guide.problems]
    assert any('Which year is the column "Approved Budget 2026" for?' in t for t in texts)
    assert any("Late Fees: $550.00" in t and "isn't printed" in t for t in texts)
    assert any("Total Income prints $120,500.00" in t and "$120,550.00" in t for t in texts)
    with pytest.raises(UseCaseError, match="don't hold up yet"):
        rg.confirm(db, board, guide.id)

    view = rg.get_guide(db, board, guide.id)
    fixes = [
        rg.Change("column", heading=A, year=2026),
        rg.Change(
            "line",
            id=next(ln["id"] for ln in view.lines if ln["name"] == "Late Fees"),
            column=A,
            amount=500,
        ),  # fmt: skip
    ]
    done = rg.edit(db, board, guide.id, fixes)
    assert done.id == guide.id and "Everything checks out" in done.message
    rg.confirm(db, board, guide.id)
    assert svc.budget_for(db, 2026)["guide_id"] == guide.id


def test_total_expenses_may_include_reserves_and_a_section_subtotal_is_a_section(
    db, board, budget_doc
):
    income = _total("Income", "section", 120_500, 125_300, "Income")
    net = _total("Net Operating Income", "other", 0, 0)  # printed, not a sum of lines
    data = {**DRAFT, "totals": [*DRAFT["totals"], income, net]}
    guide = _drafted(db, board, budget_doc, data)
    assert guide.problems == []  # 70,500 + 50,000 is the printed total expenses
    mislabeled = {**DRAFT, "totals": [_total("Total Operating Expenses", "expense", 120_500, 0)]}
    guide = _drafted(db, board, budget_doc, mislabeled)
    assert any("operating expense lines add up to $70,500.00" in p["text"] for p in guide.problems)


def test_changing_a_confirmed_guide_makes_a_new_version_that_replaces_it(db, board, budget_doc):
    first = _drafted(db, board, budget_doc)
    rg.confirm(db, board, first.id)
    paving = next(ln["id"] for ln in first.data["lines"] if ln["name"] == "Paving")
    done = rg.edit(db, board, first.id, [rg.Change("line", id=paving, kind="expense")])
    assert done.id != first.id and "new draft version" in done.message
    second = db.get(ReadingGuide, done.id)
    assert second.version == 2 and second.status == svc.DRAFT
    assert svc.budget_for(db, 2026)["guide_id"] == first.id  # still the confirmed one
    # the change makes operating lines no longer add up to the printed total
    assert any("Total Operating Expenses" in p["text"] for p in second.problems)
    rg.confirm(db, board, second.id, anyway=True)
    db.refresh(first)
    assert first.status == svc.REPLACED and first.replaced_by_id == second.id
    assert svc.budget_for(db, 2026)["guide_id"] == second.id


def test_only_the_board_reads_guides_and_only_budget_documents_are_drafted(
    db, board, budget_doc, make_user
):
    manager = Actor(make_user(Role.MANAGEMENT, "pm@example.com"), "")
    with pytest.raises(NotAllowed):
        rg.list_guides(db, manager)
    other = _doc(db, "Pool Rules", "No glass at the pool.", "governance.rules")
    with pytest.raises(NotFound):
        rg.draft(db, board, other.id, start=lambda *a, **k: True)
    with pytest.raises(UseCaseError, match="couldn't start"):
        rg.draft(db, board, budget_doc.id, start=lambda *a, **k: False)


def test_a_draft_with_no_model_or_no_text_fails_with_the_reason(db, board, budget_doc):
    done = rg.draft(db, board, budget_doc.id, start=lambda *a, **k: True)
    svc.run_draft(db, done.id, model=None)
    guide = db.get(ReadingGuide, done.id)
    if guide.status == svc.FAILED:  # no assistant configured in tests
        assert "assistant is off" in guide.error
    blank = _doc(db, "Blank Budget", " ", "finance.budgets")
    done = rg.draft(db, board, blank.id, start=lambda *a, **k: True)
    svc.run_draft(db, done.id, model=Drafter())
    assert db.get(ReadingGuide, done.id).error == "The document has no text the portal can read."


class Matcher:
    """The review's model, matching the manager's report lines to the confirmed lines."""

    def __init__(self):
        self.calls = []

    def ask(self, *, model, system, prompt, schema, pdfs=None, max_tokens=None):
        self.calls.append(prompt)
        return ModelReply(
            {
                "lines": [{"name": "Invented", "section": "", "kind": "expense", "annual": 1}],
                "map": [
                    {"report_line": "INSURANCE", "budget_line": "Insurance"},
                    {"report_line": "UTILITIES", "budget_line": "Not A Line"},
                ],
            },
            model=model,
        )


def test_the_monthly_review_reads_the_confirmed_guide_not_the_document(
    db, board, budget_doc, monkeypatch
):
    latest = _statement(11)
    latest["lines"] = [
        {"name": "INSURANCE", "kind": "expense", "ytd_actual": 20_000.0},
        {"name": "UTILITIES", "kind": "expense", "ytd_actual": 100.0},
    ]
    monkeypatch.setattr(calculate, "adopted_budget", lambda db: ("Budget", "not read"))
    reader = Matcher()
    budget, _ = calculate.map_budget(db, latest, 2026, reader)
    assert budget["source"] == "document"  # no confirmed guide yet
    _, flags = checks.review([_statement(11)], budget, [], checks.Knobs())
    assert any(f["id"] == "budget-guide" for f in flags)

    guide = _drafted(db, board, budget_doc)
    rg.confirm(db, board, guide.id)
    reader = Matcher()
    budget, _ = calculate.map_budget(db, latest, 2026, reader)
    assert budget["source"] == "guide" and budget["guide_id"] == guide.id
    assert "Common Charges | income | 120,000.00" in reader.calls[0]
    assert "not read" not in reader.calls[0]  # the document isn't reread
    assert [ln["name"] for ln in budget["lines"]][-1] == "Paving"  # the model adds no lines
    assert budget["map"] == {"INSURANCE": "Insurance", "UTILITIES": ""}
    _, flags = checks.review([_statement(11)], budget, [], checks.Knobs())
    assert not any(f["id"] == "budget-guide" for f in flags)


def test_the_reading_guides_pages_draft_edit_and_confirm(client_for, db, budget_doc, monkeypatch):
    started = []
    monkeypatch.setattr(rg.bg, "start", lambda task, fn, **kw: started.append((task, kw)) or True)
    c = client_for(Role.BOARD)
    page = c.get("/reading-guides")
    assert page.status_code == 200 and "Maple Court 2027 Budget" in page.text
    resp = c.post_form("/reading-guides/draft", {"document_id": budget_doc.id})
    assert resp.status_code == 303 and started[0][0] == "reading-guide"
    guide_id = started[0][1]["guide_id"]
    svc.run_draft(db, guide_id, model=Drafter())

    page = c.get(f"/reading-guides/{guide_id}")
    assert page.status_code == 200 and "Every figure is printed in the budget" in page.text
    late = next(ln["id"] for ln in db.get(ReadingGuide, guide_id).data["lines"]
                if ln["name"] == "Late Fees")  # fmt: skip
    resp = c.post_form(f"/reading-guides/{guide_id}", {f"line-{late}-amt-0": "550"})
    assert resp.status_code == 303
    db.expire_all()
    assert db.get(ReadingGuide, guide_id).problems  # 550 isn't printed
    resp = c.post_form(f"/reading-guides/{guide_id}", {f"line-{late}-amt-0": "500.00"})
    db.expire_all()
    assert db.get(ReadingGuide, guide_id).problems == []
    resp = c.post_form(f"/reading-guides/{guide_id}/confirm")
    assert resp.status_code == 303
    db.expire_all()
    assert db.get(ReadingGuide, guide_id).status == svc.CONFIRMED

    owner = client_for(Role.HOMEOWNER)
    assert owner.get("/reading-guides", follow_redirects=False).status_code in (302, 303, 403)


def test_onboarding_asks_for_the_budget_and_links_the_reading_guides():
    step = next(s for s in setup.STEPS if s.key == "budget")
    assert step.link == "/reading-guides" and "board member" in step.hint
