"""Suggesting regular duties the calendar is missing."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    EMBEDDING_DIM,
    Document,
    DocumentAccess,
    DocumentChunk,
    Duty,
    DutySuggestion,
    DutySuggestionRun,
    EmailMessage,
)
from app.permissions import Role
from app.services import duty_suggestions as ds
from app.services import weekly_review as wr
from app.services.reservations import tz

MONDAY = datetime(2027, 3, 1, 9, tzinfo=tz())
TODAY = MONDAY.date()


def _duty(db, title, due=TODAY + timedelta(days=60), *, repeat="yearly", owners=("board",)):
    d = Duty(title=title, details="", owners=list(owners), first_due=due, repeat=repeat)
    db.add(d)
    db.commit()
    return d


def _doc(db, title, chunks, roles):
    doc = Document(
        title=title,
        filename=f"{title}.pdf",
        content_type="application/pdf",
        size_bytes=1,
        sha256="0" * 64,
        storage_key=f"k/{title}",
        status="ready",
        updated_at=MONDAY.astimezone(UTC) - timedelta(days=200),
        access=[DocumentAccess(role=r.value) for r in roles],
    )
    doc.chunks = [
        DocumentChunk(ordinal=i, page=1, text=t, embedding=[0.0] * EMBEDDING_DIM)
        for i, t in enumerate(chunks)
    ]
    db.add(doc)
    db.commit()
    return doc


class FakeModel:
    def __init__(self, answer):
        self.answer = answer
        self.calls: list[dict] = []

    def review(self, *, system, prompt, schema):
        self.calls.append({"system": system, "prompt": prompt, "schema": schema})
        return wr.ModelReply(self.answer(prompt), model="claude-test", input_tokens=900)


def _key(prompt: str, text: str) -> str:
    """The excerpt id of the passage that mentions `text`."""
    lines = prompt.splitlines()
    i = next(n for n, ln in enumerate(lines) if text in ln)
    while not lines[i].startswith("<document"):
        i -= 1
    return lines[i].split('id="', 1)[1].split('"', 1)[0]


def _s(**kw):
    base = {
        "routine": "",
        "excerpts": [],
        "title": "",
        "details": "",
        "repeat": "yearly",
        "month": 0,
        "day": 0,
        "owner": "",
        "why": "",
    }
    return {**base, **kw}


# --- Without the assistant -----------------------------------------------------------


def test_common_routines_fill_gaps_and_stay_short(db):
    _duty(db, "Annual homeowners meeting")
    _duty(db, "Insurance renewal")
    found = ds.look(db, now=MONDAY, use_model=False)
    db.commit()
    keys = [s.key for s in found.added]
    assert found.mode == "common" and len(keys) == ds.MAX_OPEN
    assert "common:annual_meeting" not in keys and "common:insurance" not in keys
    assert keys[:3] == ["common:budget", "common:dues_notice", "common:taxes"]
    budget = found.added[0]
    assert budget.owners == ["board"] and budget.due == date(2027, 11, 1)
    assert "Most HOAs do this every year" in budget.why

    # The list stays short: nothing more until some are decided.
    again = ds.look(db, now=MONDAY, use_model=False)
    assert again.added == [] and "already" in again.message

    board = db.scalar(select(DutySuggestion).where(DutySuggestion.key == "common:budget"))
    ds.decide(db, board, _board(db), duty=None)
    db.commit()
    more = ds.look(db, now=MONDAY, use_model=False)
    db.commit()
    assert len(more.added) == 1 and more.added[0].key != "common:budget"


def _board(db):
    from app.models import User

    user = User(email="b@example.com", full_name="Pat", role="board", password_hash="x")
    db.add(user)
    db.commit()
    return user


def test_pool_routines_only_with_a_pool(db):
    assert "pool_open" not in [r.key for r in ds.routines()]  # tennis and clubhouse only
    assert "fire_safety" in [r.key for r in ds.routines()]


def test_a_look_that_reads_the_same_as_the_last_one_is_skipped(db, monkeypatch):
    monkeypatch.setattr(ds, "MAX_OPEN", 100)
    first = ds.look(db, now=MONDAY, use_model=False)
    db.commit()
    assert first.added
    second = ds.look(db, now=MONDAY, use_model=False)
    assert second.added == [] and "Nothing has changed" in second.message
    _duty(db, "Something new")
    third = ds.look(db, now=MONDAY, use_model=False)
    assert third.mode == "common" and third.added == []  # looked again; nothing new
    assert db.query(DutySuggestionRun).count() == 2


# --- With the assistant --------------------------------------------------------------


def test_the_assistant_reads_scheduled_passages_and_is_checked(db, monkeypatch):
    _duty(db, "Draft budget", repeat="yearly")
    bylaws = _doc(
        db,
        "Bylaws",
        [
            "Article 1. The name of the association.",
            "The annual meeting of the members shall be held each March.",
        ],
        [Role.BOARD],
    )
    _doc(db, "Management only", ["Mowing happens every week in summer."], [Role.MANAGEMENT])

    def answer(prompt):
        meeting = _key(prompt, "annual meeting of the members")
        return {
            "suggestions": [
                _s(excerpts=[meeting], title="Hold the annual meeting", month=3, day=15,
                   owner="board", why="The bylaws say it's held each March. See https://x.example"),
                _s(routine="insurance", title="", repeat="yearly", why=""),
                _s(excerpts=["x999"], title="Made up"),  # an id it wasn't given
                _s(routine="no_such", title="Also made up"),
                _s(routine="budget", title="Draft the budget"),  # already on the calendar
            ]
        }  # fmt: skip

    fake = FakeModel(answer)
    monkeypatch.setattr(ds, "get_model", lambda: fake)
    found = ds.look(db, now=MONDAY)
    db.commit()
    prompt = fake.calls[0]["prompt"]
    assert "each March" in prompt and "name of the association" not in prompt
    assert "Mowing" not in prompt  # management-only documents aren't read
    assert "- budget: Adopt next year's budget" in prompt
    assert found.mode == "model"
    assert [s.title for s in found.added] == [
        "Hold the annual meeting",
        "Review the association's insurance before it renews",
    ]
    meeting, insurance = found.added
    assert meeting.doc_ids == [bylaws.id] and meeting.source == "documents"
    assert meeting.due == date(2027, 3, 15) and meeting.key.startswith("title:")
    assert "http" not in meeting.why
    assert insurance.key == "common:insurance" and insurance.owners == ["board"]
    assert insurance.why == "Most HOAs have this on their calendar."
    assert db.scalar(select(DutySuggestionRun)).mode == "model"


def test_the_assistant_failing_falls_back_to_common_routines(db, monkeypatch):
    class Broken:
        def review(self, **kw):
            raise RuntimeError("down")

    monkeypatch.setattr(ds, "get_model", lambda: Broken())
    found = ds.look(db, now=MONDAY)
    assert found.mode == "common" and found.added and "couldn't be reached" in found.message


def test_suggestions_from_board_documents_are_hidden_from_others(db, make_user):
    doc = _doc(db, "Board notes", ["Each June the board walks the ponds."], [Role.BOARD])
    db.add(DutySuggestion(key="title:ponds", title="Walk the ponds", repeat="yearly",
                          due=TODAY, owners=["board"], why="", source="documents",
                          doc_ids=[doc.id]))  # fmt: skip
    db.commit()
    board = make_user(Role.BOARD, "b1@example.com")
    mgmt = make_user(Role.MANAGEMENT, "m@example.com")
    assert [s.title for s in ds.open_for(db, board)] == ["Walk the ponds"]
    assert ds.open_for(db, mgmt) == []


def test_new_suggestions_ride_along_in_board_emails(db, make_user):
    make_user(Role.BOARD, "b1@example.com", name="Pat")
    make_user(Role.MANAGEMENT, "m@example.com")
    _duty(db, "Gutters", TODAY + timedelta(days=3), repeat="none", owners=["board", "management"])
    assert wr.run_if_due(db, now=MONDAY) >= 2
    mails = {
        m.to_email: m for m in db.scalars(select(EmailMessage).where(EmailMessage.kind == "weekly"))
    }
    assert "Possibly missing from the duty calendar" in mails["b1@example.com"].text_body
    assert "Adopt next year's budget" in mails["b1@example.com"].text_body
    assert "Possibly missing" not in mails["m@example.com"].text_body
    assert db.query(DutySuggestion).count() == ds.MAX_OPEN


# --- The Duties page -----------------------------------------------------------------


@pytest.fixture
def suggestion(db):
    row = DutySuggestion(key="common:budget", title="Adopt next year's budget", repeat="yearly",
                         due=date(2027, 11, 1), owners=["board"], why="Most HOAs do.",
                         source="common", doc_ids=[])  # fmt: skip
    db.add(row)
    db.commit()
    return row


def test_adding_a_suggestion_starts_from_it_and_marks_it(client_for, db, suggestion):
    board = client_for(Role.BOARD, "board@example.com")
    page = board.get("/duties")
    assert "Adopt next year&#39;s budget" in page.text and "Possibly missing" in page.text
    form = board.get(f"/duties/new?suggestion={suggestion.id}")
    assert 'value="Adopt next year&#39;s budget"' in form.text
    assert 'value="2027-11-01"' in form.text and "Suggested because" in form.text
    resp = board.post_form("/duties", {
        "title": "Adopt the budget", "first_due": "2027-11-15", "repeat": "yearly",
        "owners": "board", "suggestion_id": str(suggestion.id),
    })  # fmt: skip
    assert resp.status_code == 303
    db.expire_all()
    duty = db.scalar(select(Duty).where(Duty.title == "Adopt the budget"))
    row = db.get(DutySuggestion, suggestion.id)
    assert row.status == "added" and row.duty_id == duty.id
    assert "Adopt next year" not in board.get("/duties").text


def test_dismissing_a_suggestion(client_for, db, suggestion):
    board = client_for(Role.BOARD, "board@example.com")
    resp = board.post_form(f"/duties/suggestions/{suggestion.id}/dismiss")
    assert resp.status_code == 303
    db.expire_all()
    assert db.get(DutySuggestion, suggestion.id).status == "dismissed"
    assert board.post_form(f"/duties/suggestions/{suggestion.id}/dismiss").status_code == 404


def test_looking_from_the_page(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    resp = board.post_form("/duties/suggestions/look")
    assert resp.status_code == 303
    assert db.query(DutySuggestion).count() == ds.MAX_OPEN
    homeowner = client_for(Role.HOMEOWNER, "h@example.com")
    assert homeowner.post_form("/duties/suggestions/look").status_code == 403
