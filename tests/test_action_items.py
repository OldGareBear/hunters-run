"""Action items read from meeting minutes and suggested as one-time duties."""

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    EMBEDDING_DIM,
    Document,
    DocumentAccess,
    DocumentCategory,
    DocumentChunk,
    Duty,
    DutySuggestion,
    User,
)
from app.permissions import Role
from app.services import action_items as ai
from app.services import doc_tagging
from app.services import duty_suggestions as ds
from app.services import weekly_review as wr
from app.services.reservations import tz

NOW = datetime(2027, 3, 1, 9, tzinfo=tz())
TODAY = NOW.date()
MINUTES = (
    "Board meeting. Present: Sam Rivers, Alex Moon. The treasurer will send the draft "
    "budget to all owners by March 15. Management to get two more quotes for the gate "
    "repair before the next meeting. The board discussed the pool hours."
)


def _doc(db, title, *, text=MINUTES, sha="a" * 64, doc_date=date(2027, 2, 20), sorted_by=""):
    doc = Document(
        title=title,
        filename=f"{title}.pdf",
        content_type="application/pdf",
        size_bytes=1,
        sha256=sha,
        storage_key=f"k/{title}",
        status="ready",
        doc_date=doc_date,
        sorted_by=sorted_by,
        access=[DocumentAccess(role=r.value) for r in (Role.BOARD, Role.MANAGEMENT)],
    )
    doc.chunks = [DocumentChunk(ordinal=0, page=1, text=text, embedding=[0.0] * EMBEDDING_DIM)]
    db.add(doc)
    db.commit()
    return doc


def _people(db):
    sam = User(email="sam@example.com", full_name="Sam Rivers", role="board", password_hash="x")
    mgr = User(email="mgr@example.com", full_name="Pat Lane", role="management",
               password_hash="x")  # fmt: skip
    owner = User(email="h@example.com", full_name="Homer", role="homeowner", password_hash="x")
    db.add_all([sam, mgr, owner])
    db.commit()
    return sam, mgr


class FakeModel:
    def __init__(self, items):
        self.items = items
        self.calls: list[dict] = []

    def review(self, *, system, prompt, schema):
        self.calls.append({"system": system, "prompt": prompt, "schema": schema})
        items = self.items(prompt) if callable(self.items) else self.items
        return wr.ModelReply({"items": items}, model="claude-test", input_tokens=500)


def _item(**kw):
    base = {"title": "", "details": "", "owner": "board", "due": "", "repeat": "none",
            "quote": ""}  # fmt: skip
    return {**base, **kw}


def _pid(prompt: str, name: str) -> str:
    line = next(ln for ln in prompt.splitlines() if name in ln and ln.startswith("- p"))
    return line[2:].split(":", 1)[0]


def _two(prompt):
    return [
        _item(title="Send the draft budget to all owners", owner=_pid(prompt, "Sam Rivers"),
              due="2027-03-15", quote="The treasurer will send the draft budget"),
        _item(title="Get two more quotes for the gate repair", owner="management",
              quote="Management to get two more quotes"),
    ]  # fmt: skip


def test_minutes_become_one_time_suggestions_with_owners_and_dates(db):
    sam, mgr = _people(db)
    doc = _doc(db, "Board Minutes Feb 2027")
    model = FakeModel(_two)
    found = ai.read_minutes(db, now=NOW, model=model)
    assert found.read == 1 and len(found.added) == 2 and found.left == 0
    rows = {r.title: r for r in db.scalars(select(DutySuggestion))}
    budget = rows["Send the draft budget to all owners"]
    assert budget.owners == ["sam@example.com"] and budget.due == date(2027, 3, 15)
    assert budget.repeat == "none" and budget.source == "minutes" and budget.doc_ids == [doc.id]
    assert budget.why.startswith("From the minutes of Feb 20, 2027")
    gate = rows["Get two more quotes for the gate repair"]
    assert gate.owners == ["management"]
    assert gate.due == date(2027, 3, 22)  # no date given: a month after the meeting
    # The assistant sees names and ids, never email addresses or homeowners.
    prompt = model.calls[0]["prompt"]
    assert "Sam Rivers" in prompt and "Pat Lane" in prompt and "Homer" not in prompt
    assert "@example.com" not in prompt and MINUTES in prompt
    assert f"p{sam.id}" in model.calls[0]["schema"]["properties"]["items"]["items"][
        "properties"]["owner"]["enum"]  # fmt: skip


def test_minutes_are_read_once_and_again_when_they_change(db):
    _people(db)
    doc = _doc(db, "Board Minutes Feb 2027")
    model = FakeModel(_two)
    ai.read_minutes(db, now=NOW, model=model)
    again = ai.read_minutes(db, now=NOW, model=model)
    assert again.read == 0 and len(model.calls) == 1
    doc.sha256 = "b" * 64
    db.commit()
    changed = ai.read_minutes(db, now=NOW, model=model)
    # Read again, but the same items aren't suggested twice.
    assert changed.read == 1 and changed.added == []
    assert db.query(DutySuggestion).count() == 2


def test_only_recent_minutes_are_read(db):
    _doc(db, "Board Minutes old", doc_date=TODAY - timedelta(days=400), sha="c" * 64)
    _doc(db, "Pool rules", sha="d" * 64)  # not minutes
    recent = _doc(db, "Annual Meeting Minutes", sha="e" * 64)
    assert ai.waiting(db, TODAY) == [recent]


def test_documents_sorted_as_minutes_count_and_others_do_not(db):
    doc_tagging.ensure_categories(db)
    sorted_minutes = _doc(db, "Notes from March", sorted_by="rules", sha="f" * 64)
    db.add(DocumentCategory(document_id=sorted_minutes.id, category_key="meetings.minutes",
                            primary=True, source="rules"))  # fmt: skip
    _doc(db, "Minutes of the budget committee", sorted_by="rules", sha="1" * 64)  # sorted elsewhere
    db.commit()
    assert ai.waiting(db, TODAY) == [sorted_minutes]


def test_items_already_on_the_calendar_or_rejected_are_skipped(db):
    _people(db)
    db.add(Duty(title="Get more quotes for the gate repair", owners=["board"],
                first_due=TODAY, repeat="none"))  # fmt: skip
    db.commit()
    _doc(db, "Board Minutes Feb 2027")
    found = ai.read_minutes(db, now=NOW, model=FakeModel(_two))
    assert [r.title for r in found.added] == ["Send the draft budget to all owners"]
    ds.decide(db, found.added[0], db.scalar(select(User).where(User.role == "board")),
              duty=None)  # fmt: skip
    db.commit()
    _doc(db, "Board Minutes Feb 2027 copy", sha="2" * 64)
    more = ai.read_minutes(db, now=NOW, model=FakeModel(_two))
    assert more.read == 1 and more.added == []


def test_bad_answers_are_cleaned_up(db):
    _people(db)
    _doc(db, "Board Minutes Feb 2027")
    items = [
        _item(title="x"),  # too short
        _item(title="Repaint the mailboxes", owner="someone else", due="2026-01-01",
              repeat="sometimes"),
    ]  # fmt: skip
    found = ai.read_minutes(db, now=NOW, model=FakeModel(items))
    [row] = found.added
    assert row.owners == ["board"] and row.repeat == "none"
    assert row.due == TODAY + timedelta(days=7)  # a past date moves to next week


def test_without_the_assistant_nothing_is_suggested(db):
    _doc(db, "Board Minutes Feb 2027")
    found = ai.read_minutes(db, now=NOW)  # tests run with the assistant off
    assert found.read == 0 and found.left == 1 and "needs the assistant" in found.message
    assert db.query(DutySuggestion).count() == 0


def test_over_budget_waits(db, monkeypatch):
    _doc(db, "Board Minutes Feb 2027")
    monkeypatch.setattr(ai.chat_limits, "month_spend_usd", lambda db, today: 1e9)
    model = FakeModel(_two)
    found = ai.read_minutes(db, now=NOW, model=model)
    assert model.calls == [] and found.read == 0 and "budget" in found.message


def test_a_failed_read_is_counted_and_tried_again(db):
    _doc(db, "Board Minutes Feb 2027")

    class Failing:
        def review(self, **kw):
            raise wr.ReviewFailed("cut off", model="claude-test", input_tokens=10)

    found = ai.read_minutes(db, now=NOW, model=Failing())
    assert found.read == 0 and ai.waiting(db, TODAY)


def test_action_items_do_not_use_up_room_for_regular_duty_suggestions(db):
    for i in range(ds.MAX_OPEN):
        db.add(DutySuggestion(key=f"minutes:1:{i}", title=f"Item {i}", repeat="none",
                              due=TODAY, owners=["board"], source="minutes"))  # fmt: skip
    db.commit()
    found = ds.look(db, now=NOW, use_model=False)
    assert len(found.added) == ds.MAX_OPEN


# --- The Duties page and sign-in -----------------------------------------------------


@pytest.fixture
def item(db):
    doc = _doc(db, "Board Minutes Feb 2027")
    row = DutySuggestion(key=f"minutes:{doc.id}:gate", title="Get quotes for the gate repair",
                         details="Two more quotes.", repeat="none", due=date(2027, 3, 22),
                         owners=["management"], why="From the minutes of Feb 20, 2027.",
                         source="minutes", doc_ids=[doc.id])  # fmt: skip
    db.add(row)
    db.commit()
    return row


def test_board_sees_action_items_on_the_duties_page_and_at_sign_in(client_for, item):
    board = client_for(Role.BOARD, "board@example.com")
    page = board.get("/duties").text
    assert "Action items" in page and "Get quotes for the gate repair" in page
    assert "Edit and add" in page and "Reject" in page
    home = board.get("/chat").text
    assert "1 action item from meeting minutes is waiting" in home
    homeowner = client_for(Role.HOMEOWNER, "h@example.com")
    assert "action item" not in homeowner.get("/chat").text


def test_adding_an_action_item_as_it_is(client_for, db, item):
    board = client_for(Role.BOARD, "board@example.com")
    resp = board.post_form(f"/duties/suggestions/{item.id}/add")
    assert resp.status_code == 303
    db.expire_all()
    duty = db.scalar(select(Duty).where(Duty.title == "Get quotes for the gate repair"))
    assert duty.repeat == "none" and duty.first_due == date(2027, 3, 22)
    assert duty.owners == ["management"]
    assert db.get(DutySuggestion, item.id).status == "added"


def test_adding_an_action_item_with_changes(client_for, db, item):
    board = client_for(Role.BOARD, "board@example.com")
    form = board.get(f"/duties/new?suggestion={item.id}").text
    assert "From the minutes of Feb 20, 2027." in form and "One time" in form
    resp = board.post_form("/duties", {
        "title": "Get three quotes for the gate", "first_due": "2027-04-01", "repeat": "none",
        "owners": "board", "suggestion_id": str(item.id),
    })  # fmt: skip
    assert resp.status_code == 303
    db.expire_all()
    duty = db.scalar(select(Duty).where(Duty.title == "Get three quotes for the gate"))
    assert duty.owners == ["board"] and duty.first_due == date(2027, 4, 1)
    row = db.get(DutySuggestion, item.id)
    assert row.status == "added" and row.duty_id == duty.id


def test_rejecting_an_action_item(client_for, db, item):
    board = client_for(Role.BOARD, "board@example.com")
    resp = board.post_form(f"/duties/suggestions/{item.id}/dismiss")
    assert resp.status_code == 303 and "action-items" in resp.headers["location"]
    db.expire_all()
    assert db.get(DutySuggestion, item.id).status == "dismissed"
    assert board.post_form(f"/duties/suggestions/{item.id}/add").status_code == 404


def test_only_duty_managers_can_add_or_read(client_for, item):
    homeowner = client_for(Role.HOMEOWNER, "h@example.com")
    assert homeowner.post_form(f"/duties/suggestions/{item.id}/add").status_code == 403
    assert homeowner.post_form("/duties/suggestions/minutes").status_code == 403


def test_the_page_script_rejects_and_adds_in_place(client_for, db, item):
    # The Duties page's script sends its row buttons with this header and gets the
    # message back, so the page doesn't reload and lose your place in a long list.
    board = client_for(Role.BOARD, "board@example.com")
    page = board.get("/duties").text
    assert "data-inline" in page and "/static/app.js?v=" in page
    fetch = {"X-Requested-With": "fetch"}
    resp = board.post_form(f"/duties/suggestions/{item.id}/dismiss", headers=fetch)
    assert resp.status_code == 200 and "Rejected" in resp.json()["message"]
    db.expire_all()
    assert db.get(DutySuggestion, item.id).status == "dismissed"
    assert (
        board.post_form(f"/duties/suggestions/{item.id}/dismiss", headers=fetch).status_code == 404
    )


def test_the_page_script_adds_in_place(client_for, db, item):
    board = client_for(Role.BOARD, "board@example.com")
    resp = board.post_form(f"/duties/suggestions/{item.id}/add",
                           headers={"X-Requested-With": "fetch"})  # fmt: skip
    assert resp.status_code == 200 and resp.json()["message"] == "Added to the calendar."
    db.expire_all()
    assert db.get(DutySuggestion, item.id).status == "added"


WAITING = (
    "Landscaping. Management met with Green Acres to review the contract. Management "
    "requested a signed price sheet and a status update, both of which are pending."
)


def test_what_management_is_waiting_on_becomes_a_follow_up_not_a_send(db):
    _people(db)
    _doc(db, "Board Minutes Feb 2027", text=WAITING)
    items = [
        _item(title="Send Green Acres the signed price sheet and a status update",
              owner="management", quote="Management requested a signed price sheet",
              owed_by="Green Acres", owed_to="management",
              thing="the signed price sheet and a status update", direction_clear=True),
    ]  # fmt: skip
    model = FakeModel(items)
    [row] = ai.read_minutes(db, now=NOW, model=model).added
    assert row.title == "Follow up with Green Acres for the signed price sheet and a status update"
    assert row.details.startswith("Green Acres owes this to management.")
    system = model.calls[0]["system"]
    assert "Who owes whom" in system and 'never "Send the roofer' in system
    fields = model.calls[0]["schema"]["properties"]["items"]["items"]["required"]
    assert {"owed_by", "owed_to", "thing", "direction_clear"} <= set(fields)


def test_a_title_that_already_points_the_right_way_is_kept(db):
    _people(db)
    _doc(db, "Board Minutes Feb 2027", text=WAITING)
    items = [
        _item(title="Get the signed price sheet from Green Acres", owner="management",
              owed_by="Green Acres", owed_to="management", thing="the signed price sheet",
              direction_clear=True),
        _item(title="Send the draft budget to all owners", owner="board",
              owed_by="the treasurer", owed_to="all owners", thing="the draft budget",
              direction_clear=True),
    ]  # fmt: skip
    rows = {r.title for r in ai.read_minutes(db, now=NOW, model=FakeModel(items)).added}
    assert rows == {"Get the signed price sheet from Green Acres",
                    "Send the draft budget to all owners"}  # fmt: skip


def test_an_item_whose_direction_is_unclear_says_to_check(db):
    _people(db)
    _doc(db, "Board Minutes Feb 2027", text=WAITING)
    items = [_item(title="Sort out the price sheet with Green Acres", owner="management",
                   details="A price sheet is pending.", direction_clear=False)]  # fmt: skip
    [row] = ai.read_minutes(db, now=NOW, model=FakeModel(items)).added
    assert row.details == f"{ai.UNCLEAR} A price sheet is pending."
