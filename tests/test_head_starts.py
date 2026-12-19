"""Hunter's head start on a duty: the budget recipe, its checks, and the board's buttons."""

from datetime import date, timedelta
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.db import utcnow
from app.models import (
    EMBEDDING_DIM,
    AuditLog,
    ChatUsage,
    Document,
    DocumentAccess,
    DocumentCategory,
    DocumentChunk,
    Duty,
    EmailAttachment,
    EmailMessage,
    HeadStart,
    HeadStartItem,
)
from app.permissions import Role
from app.services import doc_tagging, duties, duty_automations
from app.services.helpers import budget, runs, sheet
from app.services.weekly_review import ModelReply, ReviewFailed
from app.usecases import head_starts as hs
from app.usecases.base import Actor, NotAllowed, UseCaseError

TODAY = date(2027, 9, 1)

LAST_BUDGET = """Hunters Run 2027 Operating Budget
INCOME
Assessments 182,000.00
Interest 1,200.00
EXPENSES
Administrative
Management fee 24,000.00
Insurance 18,500.00
Grounds
Landscaping contract 61,000.00
Utilities
Electric 9,800.00
Reserves
Reserve contribution 40,000.00
TOTAL EXPENSES 153,300.00"""

STATEMENT = "Statement of receipts and disbursements, July 2027. Electric year to date 7,900."


def _doc(db, title, text, category, *, roles=(Role.BOARD, Role.MANAGEMENT), when=None):
    doc_tagging.ensure_categories(db)
    doc = Document(
        title=title,
        filename=f"{title}.pdf",
        content_type="application/pdf",
        size_bytes=1,
        sha256="a" * 64,
        storage_key=f"k/{title}",
        status="ready",
        doc_date=when or date(2026, 12, 1),
        sorted_by="model",
        access=[DocumentAccess(role=r.value) for r in roles],
    )
    doc.chunks = [DocumentChunk(ordinal=0, page=1, text=text, embedding=[0.0] * EMBEDDING_DIM)]
    db.add(doc)
    db.flush()
    db.add(
        DocumentCategory(document_id=doc.id, category_key=category, primary=True, source="rules")
    )
    db.commit()
    return doc


def _line(kind, section, name, last, proposed, basis="flat"):
    return {
        "kind": kind,
        "section": section,
        "name": name,
        "last_budget": last,
        "proposed": proposed,
        "basis": basis,
    }


ANSWER = {
    "lines": [
        _line("income", "Income", "Assessments", 182000, 188000, "dues up 3.3%"),
        _line("income", "Income", "Interest", 1200, 1200),
        _line("expense", "Administrative", "Management fee", 24000, 24720, "contract +3%"),
        _line("expense", "Administrative", "Insurance", 18500, 24000, "renewal quote"),
        _line("expense", "Grounds", "Landscaping contract", 61000, 61000),
        _line("expense", "Utilities", "Electric", 9800, 10500, "actuals running over"),
        _line("expense", "Reserves", "Reserve contribution", 40000, 42000, "reserve study"),
        _line("expense", "Grounds", "Tree work", 4321, 5000, "misread"),  # not in the budget
        _line("expense", "Grounds", "", 100, 100),  # no name: dropped
    ],
    "assumptions": ["Insurance renews at the broker's quote."],
    "questions": ["Should dues rise 3.3%, or should reserves take less?"],
    "cover_note": "Here's a first draft of next year's budget. Insurance is the big change.",
}


class FakeModel:
    def __init__(self, answer=ANSWER, fail=None):
        self.answer, self.fail, self.calls = answer, fail, []

    def ask(self, *, model, system, prompt, schema):
        self.calls.append({"model": model, "system": system, "prompt": prompt})
        if self.fail:
            raise self.fail
        return ModelReply(self.answer, model=model, input_tokens=20_000, output_tokens=3_000)


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr(duties, "local_today", lambda: TODAY)


@pytest.fixture
def board(make_user):
    return make_user(Role.BOARD, "treasurer@example.com", name="Terry Treasurer")


@pytest.fixture
def duty(db, board):
    fields = duties.parse_fields(
        title="Draft the budget",
        details="",
        owners="board",
        first_due="2027-10-01",
        repeat="yearly",
        hard_deadline="",
    )
    d = duties.save(db, fields, by=board)
    duty_automations.set_skill(
        db, d, skill_key="budget", note="Keep dues increases under 4%.", by=board
    )
    db.commit()
    return d


@pytest.fixture
def documents(db):
    _doc(db, "2027 Budget", LAST_BUDGET, "finance.budgets")
    _doc(db, "July 2027 financials", STATEMENT, "finance.statements", when=date(2027, 8, 10))
    _doc(
        db,
        "Management only budget notes",
        "Electric 99,999",
        "finance.budgets",
        roles=(Role.MANAGEMENT,),
        when=date(2027, 8, 1),
    )


def _ready(db, board, duty, model=None):
    started = hs.start(db, Actor(board), duty.id).id
    return runs.run(db, started, model=model or FakeModel())


# --- The recipe's own checks ----------------------------------------------------------


def test_numbers_in_reads_written_amounts():
    assert {182000, 1200, 24000, 7900} <= budget.numbers_in(LAST_BUDGET + STATEMENT)
    assert 1201 in budget.numbers_in("Fees 1,200.50")


def test_the_budget_year():
    assert budget.budget_year(date(2027, 10, 1)) == 2028
    assert budget.budget_year(date(2027, 12, 1)) == 2028
    assert budget.budget_year(date(2028, 1, 15)) == 2028


def test_lines_are_checked_and_totalled_by_code():
    lines = budget.check_lines(ANSWER["lines"], budget.numbers_in(LAST_BUDGET))
    assert len(lines) == 8  # the nameless line is dropped
    by = {line["name"]: line for line in lines}
    assert by["Tree work"]["found"] is False and by["Insurance"]["found"] is True
    assert by["Insurance"]["big"] is True and by["Electric"]["big"] is False
    t = budget.totals(lines)
    assert t["expense"] == {
        "last": 24000 + 18500 + 61000 + 9800 + 40000 + 4321,
        "proposed": 24720 + 24000 + 61000 + 10500 + 42000 + 5000,
    }
    assert t["income"]["proposed"] == 189200
    assert t["net"]["proposed"] == 189200 - t["expense"]["proposed"]


def test_silly_amounts_are_clamped():
    lines = budget.check_lines([_line("expense", "X", "Y", -5, 10**12)], set())
    assert (lines[0]["last"], lines[0]["proposed"]) == (0, budget.MAX_AMOUNT)


# --- Running one ------------------------------------------------------------------------


def test_a_head_start_drafts_the_budget_for_the_board(db, board, duty, documents):
    model = FakeModel()
    h = _ready(db, board, duty, model)
    assert h.status == "ready" and h.due == date(2027, 10, 1)
    prompt = model.calls[0]["prompt"]
    assert "Budget year: 2028" in prompt and "Keep dues increases under 4%." in prompt
    assert "Landscaping contract 61,000.00" in prompt and "Electric year to date" in prompt
    assert "99,999" not in prompt  # management-only documents aren't the board's
    assert model.calls[0]["model"] == "claude-sonnet-5-5"
    kinds = [i.kind for i in h.items]
    assert kinds == ["file", "email", "question", "note"]
    email = h.items[1]
    assert email.audience == "board" and email.subject == "Draft 2028 budget for review"
    assert "Insurance is the big change." in email.body
    assert "Expenses come to $167,220 for 2028, against $157,621 last year (+6.1%)." in email.body
    assert "1 of last year's figures weren't found" in email.body
    assert "8 lines" in h.summary and "1 to check" in h.summary
    # Its cost counts toward the month's spend, at the model's own price.
    usage = db.scalar(select(ChatUsage))
    assert usage.cost_micros == 20_000 * 2 + 3_000 * 10 == h.cost_micros
    # Hunter never marks the duty done.
    assert duties.next_due(duty, TODAY, duties.marked(db).get(duty.id)) == date(2027, 10, 1)


def test_the_spreadsheet_is_built_from_the_checked_lines(db, board, duty, documents):
    h = _ready(db, board, duty)
    data = h.items[0].data
    wb = load_workbook(BytesIO(sheet.build(data)))
    rows = [[c.value for c in row] for row in wb.active.iter_rows()]
    flat = {r[0]: r for r in rows if r and r[0]}
    assert flat["Total expenses"][1:4] == [157621, 167220, 9599]
    assert flat["  Tree work"][6].startswith("Last year's figure not found")
    assert flat["Income less expenses"][2] == 189200 - 167220
    assert "Insurance renews at the broker's quote." in [c.value for c in wb["Notes"]["A"]]
    assert sheet.filename(data) == "Draft 2028 budget.xlsx"


def test_without_a_budget_to_read_nothing_is_asked(db, board, duty):
    model = FakeModel()
    h = _ready(db, board, duty, model)
    assert h.status == "failed" and "couldn't find a budget" in h.summary
    assert model.calls == []


def test_over_the_months_budget_it_waits(db, board, duty, documents, monkeypatch):
    monkeypatch.setattr(runs.chat_limits, "month_spend_usd", lambda db, today: 1e9)
    model = FakeModel()
    h = _ready(db, board, duty, model)
    assert h.status == "failed" and "this month's budget" in h.summary and model.calls == []


def test_a_failed_answer_still_counts_its_cost(db, board, duty, documents):
    fail = ReviewFailed("stopped", model="claude-sonnet-5-5", input_tokens=100, output_tokens=50)
    h = _ready(db, board, duty, FakeModel(fail=fail))
    assert h.status == "failed" and h.cost_micros == 100 * 2 + 50 * 10


def test_it_runs_once(db, board, duty, documents):
    h = db.get(HeadStart, hs.start(db, Actor(board), duty.id).id)
    assert runs.run(db, h.id, model=FakeModel()).status == "ready"
    assert runs.run(db, h.id, model=FakeModel()) is None


def test_one_at_a_time_and_only_with_a_recipe(db, board, duty, documents):
    hs.start(db, Actor(board), duty.id)
    with pytest.raises(UseCaseError, match="already working"):
        hs.start(db, Actor(board), duty.id)
    duty_automations.set_skill(db, duty, skill_key="", note="", by=board)
    db.commit()
    with pytest.raises(UseCaseError, match="Choose what Hunter"):
        hs.start(db, Actor(board), duty.id)


def test_management_and_owners_cant_start_one(db, duty, make_user):
    for role in (Role.MANAGEMENT, Role.HOMEOWNER):
        with pytest.raises(NotAllowed):
            hs.start(db, Actor(make_user(role)), duty.id)


def test_a_redo_replaces_the_last_and_carries_the_change(db, board, duty, documents):
    first = _ready(db, board, duty)
    model = FakeModel()
    again = db.get(
        HeadStart, hs.start(db, Actor(board), duty.id, change="Hold landscaping flat.").id
    )
    runs.run(db, again.id, model=model)
    assert "Hold landscaping flat." in model.calls[0]["prompt"]
    db.refresh(first)
    assert first.status == "replaced" and hs.current(db, Actor(board), duty.id).id == again.id
    with pytest.raises(UseCaseError, match="newer one"):
        hs.set_aside(db, Actor(board), first.items[1].id)


def test_the_worker_picks_up_a_lost_hand_off_and_fails_a_stuck_one(db, board, duty, documents):
    lost = db.get(HeadStart, hs.start(db, Actor(board), duty.id).id)
    lost.created_at = utcnow() - timedelta(minutes=5)
    stuck = HeadStart(
        duty_id=duty.id,
        due=date(2028, 10, 1),
        recipe="budget",
        note="",
        status="working",
        started_at=utcnow() - timedelta(hours=1),
    )
    db.add(stuck)
    db.commit()
    assert runs.pick_up(db, model=FakeModel()) == 1
    db.refresh(lost), db.refresh(stuck)
    assert lost.status == "ready" and stuck.status == "failed"


# --- Acting on what it proposes ---------------------------------------------------------


def test_sending_the_email_reaches_the_board_with_the_spreadsheet(
    db, board, duty, documents, make_user, outbox
):
    other = make_user(Role.BOARD, "president@example.com")
    make_user(Role.MANAGEMENT, "mgr@example.com")
    make_user(Role.HOMEOWNER, "owner@example.com")
    h = _ready(db, board, duty)
    email = h.items[1]
    done = hs.send_email(db, Actor(board), email.id, subject="Draft budget", body="Edited words.")
    assert done.message == "Sent to the board (2 people)."
    sent = list(db.scalars(select(EmailMessage).order_by(EmailMessage.id)))
    assert [m.to_email for m in sent] == [board.email, other.email]
    assert all(m.kind == "head_start" and "Edited words." in m.text_body for m in sent)
    assert "read and sent by Terry Treasurer" in sent[0].text_body
    files = db.scalars(select(EmailAttachment).where(EmailAttachment.message_id == sent[0].id))
    assert [a.filename for a in files] == ["Draft 2028 budget.xlsx"]
    assert email.status == "sent" and email.body == "Edited words."
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "head_start.email_sent"))
    assert entry.details["recipients"] == 2
    with pytest.raises(UseCaseError, match="already been sent"):
        hs.send_email(db, Actor(board), email.id, subject="x", body="y")


def test_a_set_aside_spreadsheet_isnt_attached(db, board, duty, documents):
    h = _ready(db, board, duty)
    hs.set_aside(db, Actor(board), h.items[0].id)
    hs.send_email(db, Actor(board), h.items[1].id, subject="s", body="b")
    assert db.scalar(select(EmailAttachment)) is None


# --- The duty's page --------------------------------------------------------------------


def test_the_page_chooses_starts_shows_and_sends(client_for, db, documents, monkeypatch):
    monkeypatch.setattr(runs, "get_model", lambda: FakeModel())
    c = client_for(Role.BOARD, "board@example.com")
    duty = Duty(
        title="Draft the budget",
        owners=["board"],
        first_due=date(2027, 10, 1),
        repeat="yearly",
        tracked_from=TODAY,
    )
    db.add(duty)
    db.commit()
    page = c.get(f"/duties/{duty.id}").text
    assert "Automations for this duty" in page and "Choose what Hunter prepares" in page
    resp = c.post_form(f"/duties/{duty.id}/helper", {"recipe": "budget", "note": "Flat dues."})
    assert resp.status_code == 303
    page = c.get(f"/duties/{duty.id}").text
    assert "Have Hunter draft the budget" in page and "the one due Oct 1, 2027" in page
    resp = c.post_form(f"/duties/{duty.id}/head-start", {})
    assert resp.status_code == 303  # it ran after the response
    page = c.get(f"/duties/{duty.id}").text
    assert "Ready for the one due Oct 1, 2027." in page
    assert "Send to the board" in page and "Download the spreadsheet" in page
    assert "Ask Hunter to change it" in page
    file_item, email = db.scalars(select(HeadStartItem).order_by(HeadStartItem.id)).all()[:2]
    resp = c.get(f"/duties/head-start/items/{file_item.id}/file")
    assert resp.status_code == 200 and resp.content[:2] == b"PK"
    assert "Draft 2028 budget.xlsx" in resp.headers["content-disposition"]
    resp = c.post_form(
        f"/duties/head-start/items/{email.id}/send", {"subject": "Draft", "body": "Please look."}
    )
    assert resp.status_code == 303
    assert "Sent to the board" in c.get(f"/duties/{duty.id}").text


def test_management_doesnt_see_or_use_it(client_for, db, duty):
    c = client_for(Role.MANAGEMENT, "mgr@example.com")
    assert "Automations for this duty" not in c.get(f"/duties/{duty.id}").text
    assert c.post_form(f"/duties/{duty.id}/head-start", {}).status_code == 403


def test_without_the_assistant_the_page_says_so(client_for, db, duty, documents):
    c = client_for(Role.BOARD, "board@example.com")
    c.post_form(f"/duties/{duty.id}/head-start", {})
    assert "Hunter is turned off here" in c.get(f"/duties/{duty.id}").text
