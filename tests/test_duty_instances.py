"""Duty instances: marking one due date done, early or late, overdue ones that stay until
someone marks them, and the weekly review leaving done ones out."""

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import Duty, DutyInstance
from app.permissions import Role
from app.services import duties
from app.services import weekly_review as wr
from app.services.reservations import tz

TODAY = date(2027, 3, 1)  # a Monday
FETCH = {"X-Requested-With": "fetch"}


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr(duties, "local_today", lambda: TODAY)


def _duty(db, title="Clean the gutters", due=date(2027, 3, 20), repeat="yearly", **kw):
    fields = duties.parse_fields(
        title=title,
        details="",
        owners=kw.pop("owners", "board"),
        first_due=due.isoformat(),
        repeat=repeat,
        hard_deadline="",
    )
    duty = duties.save(db, fields, by=kw.pop("by"), duty=kw.pop("duty", None))
    db.commit()
    return duty


@pytest.fixture
def board(client_for):
    return client_for(Role.BOARD, "board@example.com")


def _done_rows(db) -> list[tuple[str, date]]:
    db.expire_all()
    return [(r.duty.title, r.due) for r in db.scalars(select(DutyInstance))]


# --- the schedule and its instances -------------------------------------------------


def test_marking_one_done_early_brings_up_the_next_one(db, board):
    gutters = _duty(db, by=board.user)
    duties.mark_done(db, gutters, date(2027, 3, 20), by=board.user, today=TODAY)
    db.commit()
    assert [u.duty.title for u in duties.upcoming(db, TODAY)] == []
    assert duties.next_due(gutters, TODAY, duties.marked(db)[gutters.id]) == date(2028, 3, 20)
    row = db.scalar(select(DutyInstance))
    assert row.completed_by_id == board.user.id and row.completed_at is not None


def test_one_not_marked_stays_overdue_while_later_ones_come_up(db, board):
    rent = _duty(db, "Check the reserve account", date(2027, 3, 15), "monthly", by=board.user)
    later = date(2027, 5, 20)
    items = [(u.due, u.overdue) for u in duties.upcoming(db, later, days=30)]
    assert items == [
        (date(2027, 3, 15), True),
        (date(2027, 4, 15), True),
        (date(2027, 5, 15), True),
        (date(2027, 6, 15), False),
    ]
    duties.mark_done(db, rent, date(2027, 4, 15), by=board.user, today=later)
    db.commit()
    assert [u.due for u in duties.upcoming(db, later, days=30) if u.overdue] == [
        date(2027, 3, 15),
        date(2027, 5, 15),
    ]
    assert duties.next_due(rent, later, duties.marked(db)[rent.id]) == date(2027, 3, 15)


def test_only_due_dates_from_now_on_can_be_overdue(db, board):
    """Forward only: a duty from before this release, or one added or rescheduled with a
    date in the past, has nothing overdue from before then."""
    old = Duty(title="Old", owners=["board"], first_due=date(2026, 1, 10), repeat="monthly")
    db.add(old)
    db.commit()
    assert old.tracked_from is None
    late = _duty(db, "Added late", date(2026, 6, 1), "monthly", by=board.user)
    assert late.tracked_from == TODAY
    later = date(2027, 4, 5)
    assert [(u.duty.title, u.due) for u in duties.upcoming(db, later, days=1) if u.overdue] == [
        ("Added late", date(2027, 3, 1)),
        ("Added late", date(2027, 4, 1)),
    ]
    assert duties.overdue_dates(old, {}, later) == []


def test_a_one_time_duty_dated_in_the_past_is_overdue(db, board):
    once = _duty(db, "Send the insurance form", date(2027, 2, 20), "none", by=board.user)
    assert once.tracked_from == date(2027, 2, 20)
    assert [(u.due, u.overdue) for u in duties.upcoming(db, TODAY)] == [(date(2027, 2, 20), True)]
    duties.mark_done(db, once, date(2027, 2, 20), by=board.user, today=TODAY)
    db.commit()
    assert duties.upcoming(db, TODAY) == []
    assert duties.next_due(once, TODAY, duties.marked(db)[once.id]) is None


def test_changing_the_schedule_starts_counting_again_and_other_edits_dont(db, board, monkeypatch):
    duty = _duty(db, "Walk the grounds", date(2027, 3, 5), "monthly", by=board.user)
    monkeypatch.setattr(duties, "local_today", lambda: date(2027, 5, 1))
    fields = duties.parse_fields(title="Walk the grounds", details="Bring the checklist",
                                 owners="board", first_due="2027-03-05", repeat="monthly",
                                 hard_deadline="")  # fmt: skip
    duties.save(db, fields, by=board.user, duty=duty)
    assert duty.tracked_from == TODAY  # details only
    fields.repeat = "quarterly"
    duties.save(db, fields, by=board.user, duty=duty)
    assert duty.tracked_from == date(2027, 5, 1)


def test_only_a_due_date_of_the_duty_can_be_marked(db, board):
    duty = _duty(db, "Walk the grounds", date(2027, 3, 5), "monthly", by=board.user)
    assert duties.can_mark(duty, date(2027, 4, 5), TODAY)
    assert not duties.can_mark(duty, date(2027, 4, 6), TODAY)  # not on the schedule
    assert not duties.can_mark(duty, date(2027, 2, 5), TODAY)  # before tracking started
    assert not duties.can_mark(duty, date(2030, 3, 5), TODAY)  # too far out
    with pytest.raises(duties.DutyError):
        duties.mark_done(db, duty, date(2027, 4, 6), by=board.user, today=TODAY)


# --- the Duties page ----------------------------------------------------------------


def test_mark_done_and_undo_work_in_place(db, board):
    gutters = _duty(db, due=date(2027, 3, 20), by=board.user)
    page = board.get("/duties").text
    assert f'action="/duties/{gutters.id}/done"' in page and 'value="2027-03-20"' in page

    resp = board.post_form(f"/duties/{gutters.id}/done", {"due": "2027-03-20"}, headers=FETCH)
    assert resp.status_code == 200
    assert resp.json() == {
        "message": "Marked done for Mar 20. Next due Mar 20, 2028.",
        "undo": {"action": f"/duties/{gutters.id}/not-done", "label": "Undo"},
    }
    assert _done_rows(db) == [("Clean the gutters", date(2027, 3, 20))]

    page = board.get("/duties").text
    assert 'id="done"' in page and "Done recently" in page
    assert f'action="/duties/{gutters.id}/not-done"' in page
    assert "Nothing overdue or due in the next 90 days." in page

    resp = board.post_form(f"/duties/{gutters.id}/not-done", {"due": "2027-03-20"}, headers=FETCH)
    assert resp.json() == {"message": "Mar 20 is back on the calendar."}
    assert _done_rows(db) == []


def test_the_page_shows_what_is_overdue(db, board, monkeypatch):
    duty = _duty(db, "Send the insurance form", date(2027, 2, 20), "none", by=board.user)
    page = board.get("/duties").text
    assert '<span class="pill overdue">Overdue</span>' in page
    resp = board.post_form(f"/duties/{duty.id}/done", {"due": "2027-02-20"})
    assert resp.status_code == 303  # without the page script it reloads
    resp = board.post_form(f"/duties/{duty.id}/not-done", {"due": "2027-02-20"}, headers=FETCH)
    assert resp.json()["message"] == "Feb 20 is back on the calendar, overdue."


def test_bad_dates_and_other_people_are_turned_away(db, board, client_for):
    duty = _duty(db, by=board.user)
    assert board.post_form(f"/duties/{duty.id}/done", {"due": "soon"}).status_code == 400
    assert board.post_form(f"/duties/{duty.id}/done", {"due": "2027-03-21"}).status_code == 400
    assert board.post_form("/duties/9999/done", {"due": "2027-03-20"}).status_code == 404
    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    resp = owner.post_form(f"/duties/{duty.id}/done", {"due": "2027-03-20"})
    assert resp.status_code in (302, 303, 403)
    assert _done_rows(db) == []


# --- the weekly review --------------------------------------------------------------


def _items(db, today):
    return [(c.duty.title, c.due, c.overdue, c.required) for c in wr.calendar_items(db, today)]


def test_the_weekly_review_leaves_out_done_ones_and_raises_overdue_ones(db, board):
    gutters = _duty(db, due=date(2027, 3, 4), by=board.user)
    _duty(db, "Send the insurance form", date(2027, 2, 20), "none", by=board.user)
    assert _items(db, TODAY) == [
        ("Send the insurance form", date(2027, 2, 20), True, True),
        ("Clean the gutters", date(2027, 3, 4), False, True),
    ]
    duties.mark_done(db, gutters, date(2027, 3, 4), by=board.user, today=TODAY)
    db.commit()
    assert [i[0] for i in _items(db, TODAY)] == ["Send the insurance form"]

    items = wr.calendar_items(db, TODAY)
    prompt = wr.build_prompt(wr.Audience("board", [], []), items, TODAY, wr.done_items(db, TODAY))
    assert "due 2027-02-20 (9 days overdue)" in prompt and "overdue, required" in prompt
    assert (
        "Marked done on the calendar (leave these out):\n- Clean the gutters, due 2027-03-04"
        in (prompt)
    )

    aud = wr.Audience("board", [wr.Person("u1", "a@example.com", "A", "board")], [])
    action = wr.plain_action(items[0], aud)
    assert action.overdue and action.why == "It's overdue on the duty calendar."
    assert action.action.startswith("Was due Saturday, February 20 and isn't marked done.")


def test_the_weekly_email_says_overdue(db, board):
    _duty(db, "Send the insurance form", date(2027, 2, 20), "none", by=board.user)
    monday = datetime(2027, 3, 1, 9, tzinfo=tz())
    plan = wr.plan(db, now=monday, use_model=False)
    item = next(i for d in wr.summary(plan) for i in d["items"])
    assert item["overdue"] is True and item["due"] == "2027-02-20"


def test_a_due_date_in_the_past_from_the_assistant_keeps_its_calendar_date(db, board):
    """An overdue duty can be more than a month late; its date comes from the calendar."""
    _duty(db, "Send the insurance form", date(2027, 1, 10), "none", by=board.user)
    items = wr.calendar_items(db, TODAY)
    aud = wr.Audience("board", [wr.Person("u1", "a@example.com", "A", "board")], [])
    data = {"actions": [{"calendar_item": items[0].key, "title": "Insurance form",
                         "action": "Send it.", "owners": ["u1"], "signal": "high"}]}  # fmt: skip
    (action,) = wr.validate(data, aud, items, TODAY)
    assert action.due == date(2027, 1, 10) and action.overdue
    assert TODAY - action.due > timedelta(days=30)
