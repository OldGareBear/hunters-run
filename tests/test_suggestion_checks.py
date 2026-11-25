"""Open suggestions checked again against newer documents and board email."""

from datetime import date, datetime, timedelta

from sqlalchemy import select

from app.models import EMBEDDING_DIM, Document, DocumentAccess, DocumentChunk, DutySuggestion
from app.permissions import Role
from app.services import suggestion_checks as sc
from app.services import weekly_review as wr
from app.services.reservations import tz

NOW = datetime(2027, 3, 8, 9, tzinfo=tz())
TODAY = NOW.date()


def _doc(db, title, text, *, when, roles=(Role.BOARD, Role.MANAGEMENT), source="upload"):
    doc = Document(
        title=title,
        filename=f"{title}.txt",
        content_type="text/plain",
        size_bytes=1,
        sha256=title[:1] * 64,
        storage_key=f"k/{title}",
        status="ready",
        source=source,
        doc_date=when,
        access=[DocumentAccess(role=r.value) for r in roles],
    )
    doc.chunks = [DocumentChunk(ordinal=0, page=None, text=text, embedding=[0.0] * EMBEDDING_DIM)]
    db.add(doc)
    db.commit()
    return doc


def _item(db, minutes, **kw):
    values = dict(key=f"minutes:{minutes.id}:gate", title="Get two more quotes for the gate repair",
                  details="Management to get two more quotes.", repeat="none",
                  due=date(2027, 3, 22), owners=["management"],
                  why="From the minutes of Feb 20, 2027.", source="minutes",
                  doc_ids=[minutes.id], created_at=datetime(2027, 2, 21, tzinfo=tz()))  # fmt: skip
    values.update(kw)
    row = DutySuggestion(**values)
    db.add(row)
    db.commit()
    return row


class FakeModel:
    def __init__(self, answer):
        self.answer = answer
        self.prompts: list[str] = []

    def review(self, *, system, prompt, schema):
        self.prompts.append(prompt)
        return wr.ModelReply({"items": self.answer(prompt)}, model="claude-test", input_tokens=400)


def _passage(prompt: str, words: str) -> str:
    """The id of the passage that holds `words`."""
    before = prompt[: prompt.index(words)]
    return before[before.rindex('<passage id="') + 13 :].split('"', 1)[0]


def _answer(verdict, quote, **kw):
    def answer(prompt):
        return [{"id": "S1", "verdict": verdict, "evidence": _passage(prompt, quote),
                 "quote": quote, "reason": kw.get("reason", "The board picked a quote."),
                 "due": kw.get("due", ""), "title": kw.get("title", "")}]  # fmt: skip

    return answer


MINUTES = "Board meeting. Management to get two more quotes for the gate repair."
SETTLED = ("Email from Pat, Mar 3: management sent two more quotes for the gate repair and "
           "the board picked Acme Gates.")  # fmt: skip


def test_an_item_settled_over_email_is_taken_off_with_the_quote(db):
    minutes = _doc(db, "Minutes Feb 2027", MINUTES, when=date(2027, 2, 20))
    email = _doc(db, "Gate repair quotes", SETTLED, when=date(2027, 3, 3),
                 roles=(Role.BOARD,), source="email")  # fmt: skip
    row = _item(db, minutes)
    fake = FakeModel(_answer("done", "the board picked Acme Gates"))
    found = sc.check(db, now=NOW, model=fake)
    assert found.checked == 1 and [r.id for r in found.withdrawn] == [row.id]
    db.refresh(row)
    assert row.status == "withdrawn" and row.review_doc_id == email.id
    assert row.review_note.startswith("Looks done: The board picked a quote.")
    assert "Gate repair quotes, Mar 3, 2027" in row.review_note
    # The minutes it came from aren't offered as proof, the newer email is.
    assert "Gate repair quotes" in fake.prompts[0] and "<passage" in fake.prompts[0]
    assert fake.prompts[0].count("<passage") == 1


def test_a_withdrawal_needs_a_quote_that_is_really_there(db):
    minutes = _doc(db, "Minutes Feb 2027", MINUTES, when=date(2027, 2, 20))
    _doc(db, "Gate repair quotes", SETTLED, when=date(2027, 3, 3))
    row = _item(db, minutes)

    def made_up(prompt):
        return [{"id": "S1", "verdict": "done", "evidence": _passage(prompt, "Acme Gates"),
                 "quote": "the gate repair was finished last week", "reason": "Done.",
                 "due": "", "title": ""}]  # fmt: skip

    found = sc.check(db, now=NOW, model=FakeModel(made_up))
    db.refresh(row)
    assert row.status == "open" and not found.withdrawn and row.checked_at is not None


def test_records_from_before_the_meeting_are_not_proof(db):
    minutes = _doc(db, "Minutes Feb 2027", MINUTES, when=date(2027, 2, 20))
    _doc(db, "Old gate repair quotes", SETTLED, when=date(2027, 1, 10))
    row = _item(db, minutes)
    fake = FakeModel(lambda prompt: [])
    found = sc.check(db, now=NOW, model=fake)
    db.refresh(row)
    assert fake.prompts == []  # nothing newer to read: no call to the assistant
    assert found.checked == 1 and row.status == "open" and row.checked_at is not None


def test_a_changed_date_is_applied_and_explained(db):
    minutes = _doc(db, "Minutes Feb 2027", MINUTES, when=date(2027, 2, 20))
    _doc(db, "Gate update", "The gate repair quotes are now due by April 5 instead.",
         when=date(2027, 3, 4))  # fmt: skip
    row = _item(db, minutes)
    fake = FakeModel(_answer("changed", "now due by April 5 instead", due="2027-04-05",
                             reason="The deadline moved."))  # fmt: skip
    found = sc.check(db, now=NOW, model=fake)
    db.refresh(row)
    assert [r.id for r in found.changed] == [row.id]
    assert row.status == "open" and row.due == date(2027, 4, 5)
    assert row.review_note.startswith("Updated: The deadline moved.")


def test_checks_come_round_again_only_after_the_recheck_days(db):
    minutes = _doc(db, "Minutes Feb 2027", MINUTES, when=date(2027, 2, 20))
    row = _item(db, minutes, checked_at=NOW - timedelta(days=2))
    assert sc.waiting(db, NOW) == []
    row.checked_at = NOW - timedelta(days=8)
    db.commit()
    assert sc.waiting(db, NOW) == [row]
    row.kept_at = NOW  # a person put it back: left alone
    db.commit()
    assert sc.waiting(db, NOW) == []


def test_withdrawn_items_show_with_their_source_and_can_be_put_back(client_for, db):
    minutes = _doc(db, "Minutes Feb 2027", MINUTES, when=date(2027, 2, 20))
    email = _doc(db, "Gate repair quotes", SETTLED, when=date(2027, 3, 3),
                 roles=(Role.BOARD,), source="email")  # fmt: skip
    row = _item(db, minutes, status="withdrawn", review_doc_id=email.id,
                review_note="Looks done: The board picked a quote.",
                decided_at=datetime.now(tz()))  # fmt: skip
    board = client_for(Role.BOARD, "board@example.com")
    page = board.get("/duties").text
    assert "Taken off the list" in page and "Looks done: The board picked a quote." in page
    # Management can't read the board's email, so it doesn't see what it said.
    mgr = client_for(Role.MANAGEMENT, "mgr@example.com")
    assert "Looks done" not in mgr.get("/duties").text
    assert mgr.post_form(f"/duties/suggestions/{row.id}/restore", {}).status_code == 404
    assert board.post_form(f"/duties/suggestions/{row.id}/restore", {}).status_code == 303
    db.expire_all()
    row = db.scalar(select(DutySuggestion).where(DutySuggestion.id == row.id))
    assert row.status == "open" and row.kept_at is not None and row.review_note == ""
    assert "Get two more quotes for the gate repair" in board.get("/duties").text
