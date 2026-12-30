"""Every item in the weekly review is a duty or a suggested duty, and its link closes it."""

import re
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    EMBEDDING_DIM,
    AuditLog,
    Document,
    DocumentAccess,
    DocumentCategory,
    DocumentChunk,
    Duty,
    DutyInstance,
    DutySuggestion,
    EmailMessage,
    WeeklyReview,
)
from app.permissions import Role
from app.services import doc_tagging, hunter_notes
from app.services import duties as duty_service
from app.services import duty_suggestions as ds
from app.services import review_links as links
from app.services import weekly_review as wr
from app.services.reservations import tz
from app.usecases import review_items as cases
from app.usecases.base import NotAllowed

MONDAY = datetime(2027, 3, 1, 9, tzinfo=tz())
TODAY = MONDAY.date()
# A management firm's office inbox, invited with the Management role where a test says so.
NOTIFY = "office@management.example"


def _duty(db, title, due, *, owners=("board",), repeat="none"):
    duty = Duty(title=title, details="", owners=list(owners), first_due=due, repeat=repeat)
    db.add(duty)
    db.commit()
    return duty


def _suggestion(db, title="Send the tree removal notices", *, source="minutes", **kw):
    row = DutySuggestion(
        key=f"review:{title.lower()}",
        title=title,
        details="",
        repeat="none",
        due=kw.pop("due", TODAY + timedelta(days=14)),
        owners=kw.pop("owners", ["management"]),
        why="From the August minutes.",
        source=source,
        doc_ids=kw.pop("doc_ids", []),
        **kw,
    )
    db.add(row)
    db.commit()
    return row


def _minutes(
    db, title, text, *, met, filed_days_ago=1, roles=(Role.BOARD, Role.MANAGEMENT), path=""
):
    when = MONDAY.astimezone(UTC) - timedelta(days=filed_days_ago)
    doc = Document(
        title=title,
        filename=f"{title}.pdf",
        content_type="application/pdf",
        size_bytes=len(text),
        sha256="0" * 64,
        storage_key=f"k/{title}",
        status="ready",
        source_path=path or "/Board/Minutes/x.pdf",
        doc_date=met,
        updated_at=when,
        access=[DocumentAccess(role=r.value) for r in roles],
    )
    doc.chunks = [DocumentChunk(ordinal=0, page=1, text=text, embedding=[0.0] * EMBEDDING_DIM)]
    db.add(doc)
    db.commit()
    doc.updated_at = when
    db.commit()
    return doc


def _path(email, kind, item_id, due=None):
    return links.url(email, kind, item_id, due).removeprefix("http://testserver")


def _links(body: str) -> list[str]:
    return re.findall(r"http://testserver(/review/items/\S+)", body)


# --- the links themselves -----------------------------------------------------------


def test_a_link_names_its_holder_and_item_and_cant_be_altered(db):
    token = links.make(NOTIFY, links.DUTY, 7, TODAY)
    link = links.read(token)
    assert (link.email, link.kind, link.item_id, link.due) == (NOTIFY, "duty", 7, TODAY)
    # Change one character inside the signature: changing the last ones can leave it the
    # same (they may already be the new ones, or carry only padding bits).
    i = len(token) - 5
    with pytest.raises(links.LinkError):
        links.read(token[:i] + ("A" if token[i] != "A" else "B") + token[i + 1 :])
    with pytest.raises(links.LinkError):
        links.read("nonsense")


def test_only_active_staff_hold_links(db, make_user, monkeypatch):
    board = make_user(Role.BOARD, "b@example.com")
    make_user(Role.HOMEOWNER, "h@example.com")
    make_user(Role.BOARD, "gone@example.com", active=False)
    assert links.holder(db, "B@example.com").user.id == board.id
    # An address with no account holds nothing, even one the old setting named.
    monkeypatch.setenv("MANAGEMENT_NOTIFY_EMAILS", NOTIFY)
    assert links.holder(db, NOTIFY) is None
    office = make_user(Role.MANAGEMENT, NOTIFY, name="Front Office")
    assert links.holder(db, NOTIFY).user.id == office.id
    assert links.holder(db, "h@example.com") is None
    assert links.holder(db, "gone@example.com") is None
    assert links.holder(db, "stranger@example.com") is None
    assert links.choices(links.holder(db, board.email), links.SUGGESTION) == (
        "done",
        "add",
        "reject",
    )
    assert links.choices(links.holder(db, board.email), links.DUTY) == ("done",)


# --- closing a calendar duty from the email -------------------------------------------


def test_management_marks_a_duty_done_with_a_note(db, client, make_user):
    office = make_user(Role.MANAGEMENT, NOTIFY, name="Front Office")
    duty = _duty(db, "Hazardous tree notices", date.today() + timedelta(days=3))
    path = _path(NOTIFY, links.DUTY, duty.id, duty.first_due)

    page = client.get(path)
    assert page.status_code == 200 and "Hazardous tree notices" in page.text
    assert "Mark done" in page.text
    assert db.scalar(select(DutyInstance)) is None  # opening the link changes nothing

    note = "Notices went to owners by email in August."
    page = client.post_form(path, {"choice": "done", "note": note})
    assert page.status_code == 200 and "Marked done" in page.text
    row = db.scalar(select(DutyInstance))
    assert row.due == duty.first_due and row.completed_by_id == office.id
    assert row.note == note
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "duty.done"))
    assert entry.details["by"] == NOTIFY and entry.details["via"] == "review email"

    again = client.post_form(path, {"choice": "done"})
    assert "already" in again.text
    assert len(db.scalars(select(DutyInstance)).all()) == 1
    assert "Front Office" in client.get(path).text and note in client.get(path).text


def test_a_link_stops_working_when_its_holder_leaves(db, client, make_user):
    pat = make_user(Role.BOARD, "pat@example.com")
    duty = _duty(db, "Gutters", date.today() + timedelta(days=3))
    path = _path(pat.email, links.DUTY, duty.id, duty.first_due)
    pat.is_active = False
    db.commit()
    assert client.get(path).status_code == 403
    assert client.post_form(path, {"choice": "done"}).status_code == 403
    assert db.scalar(select(DutyInstance)) is None
    assert client.get("/review/items/not-a-token").status_code == 410


# --- closing a suggested duty ----------------------------------------------------------


def test_done_already_puts_a_suggestion_on_the_calendar_marked_done(db, make_user):
    pat = make_user(Role.BOARD, "pat@example.com", name="Pat")
    row = _suggestion(db)
    token = links.make(pat.email, links.SUGGESTION, row.id)
    assert cases.show(db, token).choices == ("done", "add", "reject")

    done = cases.act(db, token, "done", note="Sent in August.")
    assert "Marked done" in done.message
    db.expire_all()
    assert row.status == "added" and row.decided_by_id == pat.id
    duty = db.get(Duty, row.duty_id)
    instance = db.scalar(select(DutyInstance).where(DutyInstance.duty_id == duty.id))
    assert duty.title == row.title and instance.note == "Sent in August."
    item = cases.show(db, token)
    assert item.state == "done" and item.choices == () and item.closed_by == "Pat"
    assert "already" in cases.act(db, token, "done").message


def test_done_already_counts_a_due_date_that_has_passed(db, make_user):
    pat = make_user(Role.BOARD, "pat@example.com")
    today = date.today()
    once = _suggestion(db, "Hazardous tree notices", due=today - timedelta(days=100))
    monthly = _suggestion(db, "Check the pond pump", due=today - timedelta(days=100))
    monthly.repeat = "monthly"
    for row in (once, monthly):
        ds.add_as_done(db, row, by=pat, today=today)
    db.commit()
    for row in (once, monthly):
        duty = db.get(Duty, row.duty_id)
        [instance] = db.scalars(select(DutyInstance).where(DutyInstance.duty_id == duty.id))
        assert row.due <= instance.due <= today  # the one done by now, not a future one
        assert duty_service.overdue_dates(duty, {instance.due: instance}, today) == []
    assert db.scalar(select(DutyInstance).where(DutyInstance.due == once.due)) is not None


def test_a_board_member_can_add_or_reject_from_the_email(db, make_user):
    pat = make_user(Role.BOARD, "pat@example.com")
    keep = _suggestion(db, "Walk the ponds")
    drop = _suggestion(db, "Repaint the gazebo")

    cases.act(db, links.make(pat.email, links.SUGGESTION, keep.id), "add")
    cases.act(db, links.make(pat.email, links.SUGGESTION, drop.id), "reject", note="Done 2025")
    db.expire_all()
    assert keep.status == "added" and db.get(Duty, keep.duty_id).title == "Walk the ponds"
    assert db.scalar(select(DutyInstance)) is None  # added, not done
    assert drop.status == "dismissed" and drop.decision_note == "Done 2025"


def test_an_address_with_no_account_cant_use_a_link(db, client):
    row = _suggestion(db)
    path = _path(NOTIFY, links.SUGGESTION, row.id)
    with pytest.raises(NotAllowed):
        cases.act(db, path.rsplit("/", 1)[1], "done")
    assert client.get(path).status_code == 403
    assert client.post_form(path, {"choice": "done"}).status_code == 403
    db.expire_all()
    assert row.status == "open"


def test_management_cant_see_a_board_only_suggestion(db, client, make_user):
    make_user(Role.MANAGEMENT, NOTIFY, name="Front Office")
    secret = _minutes(db, "Executive session minutes", "x", met=TODAY, roles=(Role.BOARD,))
    row = _suggestion(db, doc_ids=[secret.id])
    assert client.get(_path(NOTIFY, links.SUGGESTION, row.id)).status_code == 404


def test_the_duties_page_has_done_already(db, client_for):
    row = _suggestion(db, owners=["board"])
    board = client_for(Role.BOARD, "board@example.com")
    assert "Done already" in board.get("/duties").text
    resp = board.post_form(f"/duties/suggestions/{row.id}/done")
    assert resp.status_code == 303
    db.expire_all()
    assert row.status == "added" and db.scalar(select(DutyInstance)) is not None


# --- the review: every item is a duty or a suggestion ----------------------------------


def _act(**kw):
    base = {
        "calendar_item": "",
        "suggested_item": "",
        "documents": [],
        "title": "Send the tree removal notices",
        "action": "Send the notices to the owners named.",
        "why_you": "",
        "owners": [],
        "signal": "high",
        "due": "",
    }
    return {**base, **kw}


def _key(prompt, text):
    """The id the prompt gives the person or suggested item whose line mentions `text`."""
    line = next(ln for ln in prompt.splitlines() if text in ln and ln.startswith("- "))
    return line.split(":", 1)[0].lstrip("- ")


def _staff(prompt):
    return [_key(prompt, "Morgan (")]


def _doc_key(prompt, title):
    line = next(ln for ln in prompt.splitlines() if f'title="{title}' in ln)
    return line.split('id="', 1)[1].split('"', 1)[0]


@pytest.fixture
def reviewer(monkeypatch):
    class Fake:
        def __init__(self, answer):
            self.answer, self.prompts = answer, {}

        def review(self, *, system, prompt):
            audience = "board" if "for its board" in system else "management"
            self.prompts[audience] = prompt
            return wr.ModelReply(self.answer(audience, prompt), model="claude-test")

    def install(answer):
        fake = Fake(answer)
        monkeypatch.setattr(wr, "get_reviewer", lambda: fake)
        return fake

    return install


def _from_minutes(audience, prompt):
    if audience == "board":
        return {"actions": []}
    key = _doc_key(prompt, "Board meeting minutes")
    return {"actions": [_act(documents=[key], owners=_staff(prompt))]}


def test_an_item_from_minutes_becomes_a_suggestion_with_links(db, make_user, reviewer):
    make_user(Role.MANAGEMENT, "mgr@example.com", name="Morgan")
    _minutes(db, "Board meeting minutes, February", "Management to send tree notices.",
             met=TODAY - timedelta(days=10))  # fmt: skip

    reviewer(_from_minutes)
    assert wr.run_if_due(db, now=MONDAY) == 1  # Morgan, the one person in management
    row = db.scalar(select(DutySuggestion))
    assert row.title == "Send the tree removal notices" and row.source == "minutes"
    assert row.status == "open" and row.owners == ["mgr@example.com"]

    mails = {m.to_email: m for m in db.scalars(select(EmailMessage))}
    assert set(mails) == {"mgr@example.com"}
    assert len(_links(mails["mgr@example.com"].text_body)) == 3  # done, add, reject
    assert "Mark done:" in mails["mgr@example.com"].text_body


def test_a_closed_item_doesnt_come_back(db, make_user, reviewer):
    make_user(Role.MANAGEMENT, "mgr@example.com", name="Morgan")
    minutes = _minutes(db, "Board meeting minutes, February", "Management to send tree notices.",
                       met=TODAY - timedelta(days=10))  # fmt: skip
    row = _suggestion(db, doc_ids=[minutes.id])
    cases.act(db, links.make("mgr@example.com", links.SUGGESTION, row.id), "done", note="August.")

    fake = reviewer(_from_minutes)
    assert wr.run_if_due(db, now=MONDAY) == 0
    assert "Closed suggested items" in fake.prompts["management"]
    found = select(DutySuggestion).where(DutySuggestion.source.in_(ds.ACTION_SOURCES))
    assert len(db.scalars(found).all()) == 1  # nothing new


def test_an_open_suggestion_is_the_item_and_isnt_made_twice(db, make_user, reviewer):
    make_user(Role.MANAGEMENT, "mgr@example.com", name="Morgan")
    row = _suggestion(db)

    def answer(audience, prompt):
        if audience == "board":
            return {"actions": []}
        return {"actions": [_act(suggested_item=_key(prompt, row.title), title="Tree notices")]}

    reviewer(answer)
    assert wr.run_if_due(db, now=MONDAY) == 1  # Morgan
    found = select(DutySuggestion).where(DutySuggestion.source.in_(ds.ACTION_SOURCES))
    assert len(db.scalars(found).all()) == 1
    review = db.scalar(select(WeeklyReview))
    item = review.items[0]["items"][0]
    assert item["suggestion_id"] == row.id


def test_a_preview_saves_no_suggestions(db, make_user, reviewer):
    make_user(Role.MANAGEMENT, "mgr@example.com", name="Morgan")
    _minutes(db, "Board meeting minutes, February", "Management to send tree notices.",
             met=TODAY - timedelta(days=10))  # fmt: skip
    reviewer(_from_minutes)
    p = wr.plan(db, now=MONDAY)
    assert any(a.title == "Send the tree removal notices" for _, acts in p.digests for a in acts)
    found = select(DutySuggestion).where(DutySuggestion.source.in_(ds.ACTION_SOURCES))
    assert db.scalar(found) is None


def test_minutes_count_from_the_meeting_not_the_filing(db, make_user, reviewer):
    make_user(Role.BOARD, "b@example.com")
    _minutes(db, "Board meeting minutes, July", "Get landscaping bids.",
             met=TODAY - timedelta(days=200), filed_days_ago=1)  # fmt: skip
    _minutes(db, "Board meeting minutes, February", "Walk the ponds.",
             met=TODAY - timedelta(days=10), filed_days_ago=1)  # fmt: skip
    aud = next(a for a in wr.audiences(db, MONDAY) if a.name == "board")
    titles = [d.title for d in aud.docs]
    assert "Board meeting minutes, February" in titles
    assert "Board meeting minutes, July" not in titles


def test_minutes_named_any_way_count_once_sorted_as_minutes(db, make_user):
    make_user(Role.BOARD, "b@example.com")
    doc_tagging.ensure_categories(db)
    old = _minutes(db, "Board meeting 2026-07-13", "Get landscaping bids.",
                   met=TODAY - timedelta(days=200), path="/Board/Meetings/x.pdf")  # fmt: skip
    assert not wr.is_minutes(old)  # by name alone it's just a document filed yesterday
    db.add(DocumentCategory(document_id=old.id, category_key=wr.MINUTES_CATEGORY,
                            primary=True, source="rules"))  # fmt: skip
    db.commit()
    db.expire_all()
    assert wr.is_minutes(db.get(Document, old.id))
    aud = next(a for a in wr.audiences(db, MONDAY) if a.name == "board")
    assert "Board meeting 2026-07-13" not in [d.title for d in aud.docs]  # met in July


# --- Hunter knows what was done ---------------------------------------------------------


def test_hunter_hears_what_was_marked_done(db, make_user):
    board = make_user(Role.BOARD, "b@example.com")
    owner = make_user(Role.HOMEOWNER, "h@example.com")
    duty = _duty(db, "Hazardous tree notices", date.today())
    db.add(DutyInstance(duty_id=duty.id, due=duty.first_due, note="Emailed owners in August."))
    db.commit()
    notes = hunter_notes.finished_prompt(db, board)
    assert "Hazardous tree notices: marked done" in notes and "Emailed owners" in notes
    assert hunter_notes.finished_prompt(db, owner) == ""


def test_the_review_sees_who_owes_a_suggested_item(db, make_user, reviewer):
    make_user(Role.MANAGEMENT, "mgr@example.com", name="Morgan")
    row = _suggestion(db, "Follow up with Green Acres for the signed price sheet")
    row.details = "Green Acres owes this to management."
    db.commit()
    fake = reviewer(lambda audience, prompt: {"actions": []})
    wr.plan(db, now=MONDAY)
    line = next(ln for ln in fake.prompts["management"].splitlines() if "Green Acres" in ln)
    assert "details: Green Acres owes this to management." in line
    assert "Who owes whom" in wr.SYSTEM_PROMPT and "never to send it to B" in wr.SYSTEM_PROMPT
