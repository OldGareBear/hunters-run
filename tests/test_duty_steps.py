"""Steps of a duty: dated from its deadline, moving with it, and behaving like any duty."""

from datetime import date

import pytest
from sqlalchemy import select

from app.models import AuditLog, Duty
from app.permissions import Role
from app.services import duties, duty_steps
from app.usecases import duty_steps as cases
from app.usecases.base import Actor, NotAllowed, UseCaseError

TODAY = date(2027, 3, 1)


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr(duties, "local_today", lambda: TODAY)


@pytest.fixture
def board(client_for):
    return client_for(Role.BOARD, "board@example.com")


def _duty(db, user, title, due, repeat="yearly", hard="", owners="board"):
    fields = duties.parse_fields(
        title=title,
        details="",
        owners=owners,
        first_due=due.isoformat(),
        repeat=repeat,
        hard_deadline=hard,
    )
    duty = duties.save(db, fields, by=user)
    db.commit()
    return duty


def _budget(db, user):
    return _duty(db, user, "Send the final budget to owners", date(2027, 12, 1), hard="yes")


def test_offset_labels():
    assert duty_steps.offset_label(30) == "30 days before"
    assert duty_steps.offset_label(1) == "1 day before"
    assert duty_steps.offset_label(-1) == "1 day after"
    assert duty_steps.offset_label(0) == "On the deadline"


def test_a_new_step_is_dated_from_the_deadline_and_repeats_with_it(db, board):
    final = _budget(db, board.user)
    done = cases.add_step(
        db,
        Actor(board.user),
        final.id,
        title="Send the draft budget to owners",
        days=30,
        hard_deadline=True,
    )
    step = db.get(Duty, done.id)
    assert done.message == "Added: Send the draft budget to owners, 30 days before."
    assert (step.first_due, step.repeat, step.offset_days) == (date(2027, 11, 1), "yearly", 30)
    assert step.parent_id == final.id and step.owners == ["board"] and step.hard_deadline
    assert step.tracked_from == TODAY
    # A step is a duty like any other: it comes up and can be marked done.
    assert duties.next_due(step, TODAY) == date(2027, 11, 1)
    assert db.scalar(select(AuditLog).where(AuditLog.action == "duty.step_added")) is not None


def test_a_step_can_come_after_the_deadline(db, board):
    final = _budget(db, board.user)
    step = _made(
        db,
        cases.add_step(
            db, Actor(board.user), final.id, title="Send the levy notice", days=1, when="after"
        ),
    )
    assert (step.first_due, step.offset_days) == (date(2027, 12, 2), -1)


def test_moving_the_deadline_moves_its_steps(db, board):
    final = _budget(db, board.user)
    step = _made(
        db, cases.add_step(db, Actor(board.user), final.id, title="Draft the budget", days=61)
    )
    fields = duties.parse_fields(
        title=final.title,
        details="",
        owners="board",
        first_due="2027-12-10",
        repeat="yearly",
        hard_deadline="yes",
    )
    duties.save(db, fields, by=board.user, duty=final)
    db.commit()
    db.refresh(step)
    assert step.first_due == date(2027, 10, 10) and step.offset_days == 61


def test_changing_a_steps_own_date_changes_its_distance_not_its_repeat(db, board):
    final = _budget(db, board.user)
    step = _made(
        db, cases.add_step(db, Actor(board.user), final.id, title="Draft the budget", days=61)
    )
    fields = duties.parse_fields(
        title=step.title,
        details="",
        owners="board",
        first_due="2027-09-15",
        repeat="none",
        hard_deadline="",
    )
    duties.save(db, fields, by=board.user, duty=step)
    db.commit()
    assert (step.first_due, step.offset_days, step.repeat) == (date(2027, 9, 15), 77, "yearly")


def test_linking_an_existing_duty_keeps_its_dates(db, board):
    final = _duty(db, board.user, "Final budget to owners", date(2026, 12, 1), hard="yes")
    draft = _duty(db, board.user, "Distr. Draft budget to all", date(2026, 11, 1))
    tracked = draft.tracked_from
    done = cases.link_step(db, Actor(board.user), final.id, draft.id)
    assert done.message == '"Distr. Draft budget to all" is now a step, 30 days before.'
    assert (draft.offset_days, draft.first_due, draft.repeat) == (30, date(2026, 11, 1), "yearly")
    assert draft.tracked_from == tracked  # an overdue draft stays overdue


def test_linking_finds_the_nearest_deadline_in_any_year(db, board):
    final = _budget(db, board.user)  # first due Dec 1, 2027
    draft = _duty(db, board.user, "Distr. Draft budget to all", date(2026, 11, 1))
    cases.link_step(db, Actor(board.user), final.id, draft.id)
    assert (draft.offset_days, draft.first_due) == (30, date(2027, 11, 1))


def test_one_level_only(db, board):
    final = _budget(db, board.user)
    step = _made(db, cases.add_step(db, Actor(board.user), final.id, title="Draft", days=60))
    other = _duty(db, board.user, "Gutter cleaning", date(2027, 6, 1))
    with pytest.raises(UseCaseError, match="itself a step"):
        cases.link_step(db, Actor(board.user), step.id, other.id)
    with pytest.raises(UseCaseError, match="has steps of its own"):
        cases.link_step(db, Actor(board.user), other.id, final.id)
    with pytest.raises(UseCaseError, match="itself"):
        cases.link_step(db, Actor(board.user), final.id, final.id)
    with pytest.raises(UseCaseError, match="within a year"):
        cases.add_step(db, Actor(board.user), final.id, title="Way early", days=400)


def test_unlinking_keeps_the_dates(db, board):
    final = _budget(db, board.user)
    step = _made(db, cases.add_step(db, Actor(board.user), final.id, title="Draft", days=60))
    cases.unlink_step(db, Actor(board.user), step.id)
    assert step.parent_id is None and step.offset_days is None
    assert step.first_due == date(2027, 10, 2) and step.repeat == "yearly"


def test_deleting_the_deadline_deletes_its_steps(db, board):
    final = _budget(db, board.user)
    step = _made(db, cases.add_step(db, Actor(board.user), final.id, title="Draft", days=60))
    other = _duty(db, board.user, "Insurance renewal", date(2027, 6, 1))
    ids, other_id = [final.id, step.id], other.id
    resp = board.post_form(f"/duties/{final.id}/delete", {})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/duties")
    db.expire_all()
    assert db.scalar(select(Duty).where(Duty.id.in_(ids))) is None
    assert db.scalar(select(Duty).where(Duty.id == other_id)) is not None


def test_deleting_a_step_from_its_page_keeps_the_deadline(db, board):
    final = _budget(db, board.user)
    step = _made(db, cases.add_step(db, Actor(board.user), final.id, title="Test step", days=60))
    step_id, final_id = step.id, final.id
    page = board.get(f"/duties/{step_id}").text
    assert "Edit step" in page and "Delete this step" in page
    resp = board.post_form(f"/duties/{step_id}/delete", {})
    assert resp.status_code == 303
    assert resp.headers["location"].startswith(f"/duties/{final_id}")
    db.expire_all()
    assert db.scalar(select(Duty).where(Duty.id == step_id)) is None
    assert db.scalar(select(Duty).where(Duty.id == final_id)) is not None
    audits = db.scalars(select(AuditLog).where(AuditLog.action == "duty.deleted")).all()
    assert [a.target_id for a in audits] == [str(step_id)]


def test_deleting_a_step_from_the_list_stays_on_the_list(db, board):
    final = _budget(db, board.user)
    step = _made(db, cases.add_step(db, Actor(board.user), final.id, title="Test step", days=60))
    resp = board.post_form(f"/duties/{step.id}/delete", {"back": "list"})
    assert resp.status_code == 303 and resp.headers["location"].split("?")[0] == "/duties"


def test_homeowners_cant_delete(db, board, make_user):
    final = _budget(db, board.user)
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    with pytest.raises(NotAllowed):
        cases.delete_duty(db, Actor(owner), final.id)


def test_homeowners_cant_add_steps(db, board, make_user):
    final = _budget(db, board.user)
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    with pytest.raises(NotAllowed):
        cases.add_step(db, Actor(owner), final.id, title="Sneaky", days=10)


def test_the_pages(db, board):
    final = _budget(db, board.user)
    draft = _duty(db, board.user, "Distr. Draft budget to all", date(2026, 11, 1))
    page = board.get(f"/duties/{final.id}").text
    assert "Steps before the deadline" in page and "Distr. Draft budget to all" in page
    resp = board.post_form(f"/duties/{final.id}/steps/link", {"step_id": str(draft.id)})
    assert resp.status_code in (200, 303)
    resp = board.post_form(
        f"/duties/{final.id}/steps", {"title": "Draft the budget", "days": "61", "when": "before"}
    )
    assert resp.status_code in (200, 303)
    page = board.get(f"/duties/{final.id}").text
    assert "61 days before" in page and "30 days before" in page
    assert f'action="/duties/{draft.id}/delete"' in page
    assert "Delete this duty and its steps" in page
    listing = board.get("/duties").text
    assert "30 days before the deadline of" in listing
    assert "2 steps before it" in listing
    step_page = board.get(f"/duties/{draft.id}").text
    assert "This is one step of" in step_page and "Keep it as a separate duty" in step_page
    resp = board.post_form(f"/duties/{draft.id}/unlink", {})
    assert resp.status_code in (200, 303)
    db.expire_all()
    assert db.scalar(select(Duty).where(Duty.id == draft.id)).parent_id is None


def _made(db, done):
    """The duty a use case made, loaded by the id it hands back."""
    return db.get(Duty, done.id)
