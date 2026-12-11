"""Closing duties and action items, and previewing the weekly review, from any client:
the use cases, and the MCP tools over them."""

import re
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    AuditLog,
    Duty,
    DutyInstance,
    DutySuggestion,
    EmailMessage,
    WeeklyReview,
)
from app.permissions import Role
from app.services import access_tokens as token_service
from app.services import duties as duty_service
from app.services import review_links as links
from app.services import weekly_review as wr
from app.services.reservations import tz
from app.usecases import duties as cases
from app.usecases import weekly_review as review
from app.usecases.base import Actor, NotAllowed, NotFound, UseCaseError

TODAY = duty_service.local_today()
NOTIFY = "office@management.example"  # on the management notify list in conftest


def _suggestion(db, title="Send the tree removal notices", **kw):
    row = DutySuggestion(
        key=f"review:{title.lower()}",
        title=title,
        details="",
        repeat="none",
        due=kw.pop("due", TODAY - timedelta(days=60)),
        owners=["management"],
        why="From the August minutes.",
        source=kw.pop("source", "minutes"),
        doc_ids=[],
        **kw,
    )
    db.add(row)
    db.commit()
    return row


def _audit(db, action):
    return db.scalars(select(AuditLog).where(AuditLog.action == action)).all()


# --- Action items ----------------------------------------------------------------------


def test_the_board_and_management_see_open_action_items(db, make_user):
    row = _suggestion(db)
    _suggestion(db, "Walk the ponds", status="dismissed")
    board = Actor(make_user(Role.BOARD, "chair@example.com"))
    items = cases.action_items(db, board)
    assert [i.id for i in items] == [row.id]
    assert items[0].owners == ("Management",) and items[0].source == "minutes"
    assert cases.action_items(db, Actor(make_user(Role.MANAGEMENT, "m@example.com")))
    with pytest.raises(NotAllowed):
        cases.action_items(db, Actor(make_user(Role.HOMEOWNER, "o@example.com")))


def test_done_puts_it_on_the_calendar_done_and_it_stays_closed(db, make_user):
    row = _suggestion(db)
    board = Actor(make_user(Role.BOARD, "chair@example.com"), ip="1.2.3.4")
    done = cases.close_action_item(db, board, row.id, cases.DONE,
                                   note="  Management emailed\nthe notices.  ")  # fmt: skip
    assert "won’t come up in the review again" in done.message
    db.refresh(row)
    assert row.status == "added" and row.decision_note == "Management emailed the notices."
    instance = db.scalar(select(DutyInstance).where(DutyInstance.duty_id == row.duty_id))
    assert instance.note == "Management emailed the notices."
    assert instance.completed_by_id == board.user.id
    (entry,) = _audit(db, "duty_suggestion.done")
    assert entry.ip == "1.2.3.4" and entry.details["duty"] == row.duty_id
    assert cases.action_items(db, board) == ()
    with pytest.raises(UseCaseError, match="already decided"):
        cases.close_action_item(db, board, row.id, cases.REJECT)


def test_add_puts_it_on_the_calendar_still_to_do(db, make_user):
    row = _suggestion(db, due=TODAY + timedelta(days=10))
    board = Actor(make_user(Role.BOARD, "chair@example.com"))
    done = cases.close_action_item(db, board, row.id, cases.ADD)
    assert "Added" in done.message
    db.refresh(row)
    duty = db.get(Duty, row.duty_id)
    assert row.status == "added" and duty.first_due == TODAY + timedelta(days=10)
    assert db.scalar(select(DutyInstance).where(DutyInstance.duty_id == duty.id)) is None


def test_reject_closes_it_with_no_duty(db, make_user):
    row = _suggestion(db)
    board = Actor(make_user(Role.BOARD, "chair@example.com"))
    cases.close_action_item(db, board, row.id, cases.REJECT, note="Not ours to do.")
    db.refresh(row)
    assert row.status == "dismissed" and row.duty_id is None
    assert row.decision_note == "Not ours to do."
    assert db.scalar(select(Duty)) is None
    assert _audit(db, "duty_suggestion.dismissed")


def test_a_bad_choice_or_id_changes_nothing(db, make_user):
    row = _suggestion(db)
    board = Actor(make_user(Role.BOARD, "chair@example.com"))
    with pytest.raises(UseCaseError, match="done, add or reject"):
        cases.close_action_item(db, board, row.id, "maybe")
    with pytest.raises(NotFound):
        cases.close_action_item(db, board, row.id + 99, cases.DONE)
    with pytest.raises(NotAllowed):
        cases.close_action_item(db, Actor(make_user(Role.HOMEOWNER)), row.id, cases.DONE)
    db.refresh(row)
    assert row.status == "open"


# --- Calendar duties -------------------------------------------------------------------


def test_a_calendar_duty_is_marked_done_once(db, make_user):
    due = TODAY - timedelta(days=3)
    duty = Duty(title="Post the meeting notice", owners=["board"], first_due=due, repeat="none",
                tracked_from=due)  # fmt: skip
    db.add(duty)
    db.commit()
    board = Actor(make_user(Role.BOARD, "chair@example.com"))
    done = cases.mark_done(db, board, duty.id, due, note="Posted on the board.")
    assert done.id == duty.id and "Post the meeting notice" in done.message
    instance = db.scalar(select(DutyInstance))
    assert instance.due == due and instance.note == "Posted on the board."
    again = cases.mark_done(db, board, duty.id, due)
    assert "already marked done" in again.message
    assert len(_audit(db, "duty.done")) == 1
    with pytest.raises(UseCaseError, match="due dates"):
        cases.mark_done(db, board, duty.id, due + timedelta(days=1))
    with pytest.raises(NotFound):
        cases.mark_done(db, board, duty.id + 99, due)


# --- Previewing the weekly review ------------------------------------------------------

MONDAY = datetime(2027, 3, 1, 9, tzinfo=tz())


@pytest.fixture
def staff(db, make_user):
    admin = make_user(Role.ADMIN, "gary@example.com", name="Gary")
    make_user(Role.MANAGEMENT, "mgr@example.com", name="Morgan")
    make_user(Role.BOARD, "chair@example.com", name="Casey")
    db.add(Duty(title="Send the spring newsletter", owners=["management", "board"],
                first_due=MONDAY.date() + timedelta(days=3), repeat="none"))  # fmt: skip
    db.commit()
    return Actor(admin)


def test_a_preview_shows_who_would_get_what_and_sends_nothing(db, staff):
    p = review.preview(db, staff, now=MONDAY)
    sent_to = {e.to for e in p.emails}
    assert {"mgr@example.com", NOTIFY} <= sent_to
    morgan = next(e for e in p.emails if e.to == "mgr@example.com")
    assert morgan.role == "management" and morgan.subject.startswith("This week:")
    item = morgan.items[0]
    assert item.duty_id is not None and item.due == MONDAY.date() + timedelta(days=3)
    assert p.copies_sent_to == ""
    assert db.scalar(select(EmailMessage)) is None
    assert db.scalar(select(WeeklyReview)) is None  # this week's real review still goes out
    (entry,) = _audit(db, "weekly_review.previewed")
    assert entry.actor_id == staff.user.id


def test_only_one_role_and_copies_go_only_to_the_person_asking(db, staff):
    p = review.preview(db, staff, role="management", email_me=True, now=MONDAY)
    assert {e.role for e in p.emails} == {"management"}
    assert p.copies_sent_to == "gary@example.com"
    mails = db.scalars(select(EmailMessage)).all()
    assert len(mails) == len(p.emails) and {m.to_email for m in mails} == {"gary@example.com"}
    copy = next(m for m in mails if "Copy for Morgan" in m.subject)
    assert "A copy of the weekly review email for Morgan" in copy.text_body
    assert "mgr@example.com" in copy.text_body and "Hi Morgan," in copy.text_body
    tokens = re.findall(r"/review/items/([^?\s]+)", copy.text_body)
    assert tokens and all(links.read(t).email == "gary@example.com" for t in tokens)


def test_the_real_email_has_no_copy_note(db, staff):
    wr.run_if_due(db, now=MONDAY)
    mail = db.scalar(select(EmailMessage).where(EmailMessage.to_email == "mgr@example.com"))
    assert "A copy of the weekly review" not in mail.text_body
    tokens = re.findall(r"/review/items/([^?\s]+)", mail.text_body)
    assert tokens and all(links.read(t).email == "mgr@example.com" for t in tokens)


def test_only_admins_preview_and_roles_are_checked(db, staff, make_user):
    with pytest.raises(NotAllowed):
        review.preview(db, Actor(make_user(Role.BOARD, "b2@example.com")), now=MONDAY)
    with pytest.raises(UseCaseError, match="board, management or admin"):
        review.preview(db, staff, role="owners", now=MONDAY)


# --- The MCP tools ---------------------------------------------------------------------


def _token(db, user, scope):
    _, secret = token_service.issue(db, user, "Claude", 30, scope)
    db.commit()
    return secret


def _mcp(client, token, method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    resp = client.post("/mcp", json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _names(client, token):
    return {t["name"] for t in _mcp(client, token, "tools/list")["result"]["tools"]}


def test_the_tools_need_the_role_and_for_changes_the_tick(client, db, make_user):
    board = make_user(Role.BOARD, "chair@example.com")
    admin = make_user(Role.ADMIN, "gary@example.com")
    owner = make_user(Role.HOMEOWNER, "o@example.com")
    changes = {"mark_duty_done", "close_action_item"}
    assert "list_action_items" in _names(client, _token(db, board, "read"))
    assert not changes & _names(client, _token(db, board, "read"))
    assert changes <= _names(client, _token(db, board, "read write"))
    assert "preview_weekly_review" not in _names(client, _token(db, board, "read write"))
    assert "preview_weekly_review" in _names(client, _token(db, admin, "read write"))
    assert not {"list_action_items", *changes} & _names(client, _token(db, owner, "read write"))


def test_closing_an_action_item_through_the_tool(client, db, make_user):
    row = _suggestion(db)
    token = _token(db, make_user(Role.BOARD, "chair@example.com"), "read write")
    listed = _mcp(client, token, "tools/call", {"name": "list_action_items", "arguments": {}})
    items = listed["result"]["structuredContent"]["action_items"]
    assert items[0]["id"] == row.id and items[0]["due"] == row.due.isoformat()
    args = {"action_item_id": row.id, "choice": "done", "note": "Emailed the owners."}
    answer = _mcp(client, token, "tools/call", {"name": "close_action_item", "arguments": args})
    result = answer["result"]
    assert not result.get("isError") and result["structuredContent"]["action_item_id"] == row.id
    db.refresh(row)
    assert row.status == "added"
    again = _mcp(client, token, "tools/call", {"name": "close_action_item", "arguments": args})
    assert again["result"]["isError"] is True


def test_marking_a_duty_done_through_the_tool(client, db, make_user):
    due = TODAY - timedelta(days=1)
    duty = Duty(title="Post the meeting notice", owners=["board"], first_due=due, repeat="none",
                tracked_from=due)  # fmt: skip
    db.add(duty)
    db.commit()
    token = _token(db, make_user(Role.BOARD, "chair@example.com"), "read write")
    args = {"duty_id": duty.id, "due": due.isoformat()}
    answer = _mcp(client, token, "tools/call", {"name": "mark_duty_done", "arguments": args})
    assert not answer["result"].get("isError"), answer
    assert db.scalar(select(DutyInstance)).due == due


def test_a_preview_can_give_counts_only(db, staff):
    p = review.preview(db, staff, email_me=True, items=False, now=MONDAY)
    morgan = next(e for e in p.emails if e.to == "mgr@example.com")
    assert morgan.items == () and (morgan.from_calendar, morgan.inferred) == (1, 0)
    mails = db.scalars(select(EmailMessage)).all()
    assert {m.to_email for m in mails} == {"gary@example.com"}
    assert any("Send the spring newsletter" in m.text_body for m in mails)  # it's in the email


def test_add_can_put_an_item_on_the_calendar_under_new_wording(db, make_user):
    row = _suggestion(db, due=TODAY + timedelta(days=10))
    board = Actor(make_user(Role.BOARD, "chair@example.com"))
    with pytest.raises(UseCaseError, match="only goes with add"):
        cases.close_action_item(db, board, row.id, cases.REJECT, title="Something else")
    wording = "  Follow up with the roofer\nfor the contract "
    done = cases.close_action_item(db, board, row.id, cases.ADD, title=wording)
    assert 'Added "Follow up with the roofer for the contract"' in done.message
    db.refresh(row)
    assert db.get(Duty, row.duty_id).title == "Follow up with the roofer for the contract"
