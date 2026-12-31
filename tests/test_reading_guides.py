"""Reading guides: how the portal reads an HOA's adopted budget, drafted once by the
stronger model, checked by code against the document, edited and confirmed by the board,
and read by the monthly finance review in place of the document. A made-up community's
budget throughout."""

from __future__ import annotations

from datetime import date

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

    def ask(self, *, model, system, prompt, schema, pdfs=None, max_tokens=None, **how):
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

    def ask(self, *, model, system, prompt, schema, pdfs=None, max_tokens=None, **how):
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


# --- The account map ------------------------------------------------------------------

REPORT_LINES = [
    {"name": "COMMON CHARGES", "kind": "income", "ytd_actual": 100_000.0, "annual_budget": 120_000},
    {"name": "LATE CHARGES", "kind": "expense", "ytd_actual": 300.0, "annual_budget": 500},
    {"name": "LANDSCAPING", "kind": "expense", "ytd_actual": 30_000.0, "annual_budget": 40_000},
    {"name": "UTILITIES E&G", "kind": "expense", "ytd_actual": 9_500.0, "annual_budget": 9_000},
    {"name": "ELECTRIC", "kind": "expense", "ytd_actual": -1_000.0, "annual_budget": None},
    {"name": "INSURANCE", "kind": "expense", "ytd_actual": 20_000.0, "annual_budget": 21_500},
    {"name": "PRIOR YEAR ADJUSTMENT", "kind": "expense", "ytd_actual": 50.0, "annual_budget": None},
]
GE = ["Gas & Electric"]
MAP_DRAFT = {
    "entries": [
        {"report_line": "COMMON CHARGES", "budget_lines": ["Common Charges"], "note": ""},
        {"report_line": "LATE CHARGES", "budget_lines": ["Late Fees"], "note": "late fees"},
        {"report_line": "LANDSCAPING", "budget_lines": ["Landscaping"], "note": ""},
        {"report_line": "UTILITIES E&G", "budget_lines": GE, "note": "gas and electric"},
        {"report_line": "ELECTRIC", "budget_lines": GE, "note": "a credit on the same bill"},
        {"report_line": "INSURANCE", "budget_lines": ["Insurance"], "note": ""},
        {"report_line": "PRIOR YEAR ADJUSTMENT", "budget_lines": [], "note": "not budgeted"},
    ],
    "notes": ["The report prints gas and electric together, with credits on their own line."],
}


def _statements(monkeypatch, lines=REPORT_LINES):
    from app.services.finances import reports as finance_reports

    st = {**_statement(11), "lines": lines}
    monkeypatch.setattr(finance_reports, "statements", lambda db: [(None, st)])
    return st


def _confirmed_budget(db, board, budget_doc):
    guide = _drafted(db, board, budget_doc)
    rg.confirm(db, board, guide.id)
    return guide


def _mapped(db, board, data=None) -> ReadingGuide:
    done = rg.draft_account_map(db, board, start=lambda *a, **k: True)
    drafter = Drafter(data or MAP_DRAFT)
    svc.run_draft(db, done.id, model=drafter)
    return db.get(ReadingGuide, done.id)


def test_the_account_map_needs_a_confirmed_budget_and_a_report(db, board, budget_doc, monkeypatch):
    _statements(monkeypatch)
    with pytest.raises(UseCaseError, match="Confirm how to read the adopted budget first"):
        rg.draft_account_map(db, board, start=lambda *a, **k: True)
    _confirmed_budget(db, board, budget_doc)
    _statements(monkeypatch, lines=[])
    with pytest.raises(UseCaseError, match="No management report"):
        rg.draft_account_map(db, board, start=lambda *a, **k: True)


def test_an_account_map_groups_what_the_report_combines_and_is_checked(
    db, board, budget_doc, monkeypatch
):
    _statements(monkeypatch)
    _confirmed_budget(db, board, budget_doc)
    guide = _mapped(db, board)
    assert guide.status == svc.DRAFT and guide.problems == []
    view = rg.get_guide(db, board, guide.id)
    ge = next(g for g in view.groups if g["budget_lines"] == GE)
    assert ge["report_lines"] == ["UTILITIES E&G", "ELECTRIC"] and ge["annual"] == 9_000
    assert ge["manager_budget"] == 9_000 and ge["agrees"]
    assert "Reserve Contribution" in view.uncovered and "Paving" in view.uncovered

    wrong = {
        **MAP_DRAFT,
        "entries": [
            {
                "report_line": "INSURANCE",
                "budget_lines": ["Insurance", "Reserve Contribution"],
                "note": "",
            },  # fmt: skip
            {"report_line": "LANDSCAPING", "budget_lines": ["Lawn"], "note": ""},
        ],
    }
    guide = _mapped(db, board, wrong)
    texts = [p["text"] for p in guide.problems]
    assert any('the budget has no line "Lawn"' in t for t in texts)
    assert any("different kinds (expense, reserve)" in t for t in texts)
    assert any("COMMON CHARGES: give its budget line" in t for t in texts)  # left out


def test_a_match_the_managers_own_budget_disagrees_with_is_a_problem(
    db, board, budget_doc, monkeypatch
):
    _statements(monkeypatch)
    _confirmed_budget(db, board, budget_doc)
    entries = [
        {**e, "budget_lines": ["Insurance"]} if e["report_line"] == "LANDSCAPING" else e
        for e in MAP_DRAFT["entries"]
    ]
    guide = _mapped(db, board, {**MAP_DRAFT, "entries": entries})
    text = next(p["text"] for p in guide.problems if p["text"].startswith("Insurance:"))
    assert "the budget has $21,500.00 a year" in text and "budgets $61,500.00" in text
    with pytest.raises(UseCaseError):
        rg.confirm(db, board, guide.id)
    rg.confirm(db, board, guide.id, anyway=True)  # the board can say the manager differs


def test_the_review_compares_by_the_confirmed_map_without_the_model(
    db, board, budget_doc, monkeypatch
):
    latest = _statements(monkeypatch)
    _confirmed_budget(db, board, budget_doc)
    guide = _mapped(db, board)
    rg.confirm(db, board, guide.id)

    class NoModel:
        def ask(self, **kw):
            raise AssertionError("the confirmed map needs no model")

    budget, cost = calculate.map_budget(db, latest, 2026, NoModel())
    assert cost == 0 and budget["account_map"] == guide.id
    assert budget["map"]["UTILITIES E&G"] == GE and budget["map"]["PRIOR YEAR ADJUSTMENT"] == []
    figures, flags = checks.review([latest], budget, [], checks.Knobs())
    rows = {r["name"]: r for r in figures["budget_lines"]}
    assert rows["Gas & Electric"]["ytd_actual"] == 8_500  # 9,500 less the 1,000 credit
    assert rows["Late Fees"]["ytd_actual"] == 300  # income, though the report says expense
    assert not any(u["name"] == "PRIOR YEAR ADJUSTMENT" for u in figures.get("unmapped", []))
    assert not any(f["id"] == "account-map" for f in flags)

    latest["lines"] = [*REPORT_LINES, {"name": "SNOW REMOVAL", "kind": "expense",
                                       "ytd_actual": 2_000.0, "annual_budget": None}]  # fmt: skip
    budget, _ = calculate.map_budget(db, latest, 2026, NoModel())
    _, flags = checks.review([latest], budget, [], checks.Knobs())
    flag = next(f for f in flags if f["id"] == "account-map")
    assert "1 line(s)" in flag["title"] and "SNOW REMOVAL" in flag["detail"]


def test_report_lines_compared_together_without_a_map_are_one_line():
    group = checks.budget_groups({"A": ["Gas", "Electric"], "B": "Electric", "C": "Water"})
    assert group == {"Gas": "Gas + Electric", "Electric": "Gas + Electric"}


def test_the_account_map_page_edits_and_confirms(client_for, db, budget_doc, monkeypatch):
    started = []
    monkeypatch.setattr(rg.bg, "start", lambda task, fn, **kw: started.append(kw) or True)
    _statements(monkeypatch)
    c = client_for(Role.BOARD)
    board = Actor(c.user, "")
    _confirmed_budget(db, board, budget_doc)
    assert "Match the report&#39;s lines to the budget" in c.get("/reading-guides").text or (
        "Match the report's lines to the budget" in c.get("/reading-guides").text
    )
    resp = c.post_form("/reading-guides/account-map/draft")
    assert resp.status_code == 303
    gid = started[-1]["guide_id"]
    svc.run_draft(db, gid, model=Drafter(MAP_DRAFT))
    page = c.get(f"/reading-guides/{gid}")
    assert page.status_code == 200 and "Compared together" in page.text
    entry = next(e["id"] for e in db.get(ReadingGuide, gid).data["entries"]
                 if e["report_line"] == "ELECTRIC")  # fmt: skip
    c.post_form(f"/reading-guides/{gid}", {f"entry-{entry}-lines": "Gas & Electric + Insurance"})
    db.expire_all()
    assert db.get(ReadingGuide, gid).data["entries"][4]["budget_lines"] == [*GE, "Insurance"]
    c.post_form(f"/reading-guides/{gid}/confirm")
    db.expire_all()
    assert db.get(ReadingGuide, gid).status == svc.CONFIRMED


def test_the_email_writer_is_told_how_the_map_files_each_line(db, board, budget_doc, monkeypatch):
    from app.services import automation_reads as reads
    from app.services import scheduled_automations as sched
    from app.services.finances import sources

    latest = _statements(monkeypatch)
    _confirmed_budget(db, board, budget_doc)
    guide = _mapped(db, board)
    rg.confirm(db, board, guide.id)
    budget, _ = calculate.map_budget(db, latest, 2026, None)
    figures, flags = checks.review([latest], budget, [], checks.Knobs())
    figures["account_map"] = budget["account_map"]
    assert figures["outside_by_map"] == [{"name": "PRIOR YEAR ADJUSTMENT", "ytd_actual": 50.0}]
    text = sources._budget(figures, flags).text
    assert "go by this comparison and the board's filing, not the report" in text
    assert (
        "Gas & Electric: $8,500.00 of $9,000.00" in text and "from UTILITIES E&G, ELECTRIC" in text
    )
    assert "has no line for these report lines" in text and "PRIOR YEAR ADJUSTMENT $50.00" in text

    worked = reads.Source(key="b", kind="finance", title="Against the budget", text="x",
                          calculated=True)  # fmt: skip
    plain = reads.Source(key="r", kind="finance", title="The report", text="y")
    prompt = sched.build_prompt(
        reads.Reading(role=reads.Role.BOARD, sources=[worked, plain]), date(2026, 12, 29)
    )
    assert 'key="b" kind="finance" title="Against the budget" worked_out="portal">' in prompt
    assert 'key="r" kind="finance" title="The report">' in prompt
    assert 'worked_out="portal" was worked out by the portal' in sched.SYSTEM
