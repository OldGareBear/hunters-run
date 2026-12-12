"""The portal's own automations: the weekly todo email, inferred todos and the note before
board meetings, which the board can pause, turn off or change by rewriting the words."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import Automation, Community
from app.permissions import Role
from app.services import automations as auto
from app.services import starter_automations as starters
from app.services import weekly_review as wr
from app.services.reservations import tz
from app.tenancy import DEFAULT_COMMUNITY_ID

MONDAY = datetime(2026, 12, 14, 8, 0, tzinfo=tz())


class Fake:
    def __init__(self, data):
        self.data = data
        self.systems: list[str] = []

    def review(self, *, system, prompt, schema=None):
        self.systems.append(system)
        return wr.ModelReply(self.data, model="claude-test")


@pytest.fixture
def answer(monkeypatch):
    def install(values=None, understood=True, problem=""):
        f = Fake({"understood": understood, "problem": problem, "values": values or {}})
        monkeypatch.setattr(wr, "get_reviewer", lambda: f)
        return f

    return install


def _row(db, key) -> Automation:
    starters.ensure(db)
    db.commit()
    return db.scalar(select(Automation).where(Automation.builtin == key))


def _own(db) -> dict:
    db.expire_all()
    return dict(db.get(Community, DEFAULT_COMMUNITY_ID).settings or {})


def test_the_board_sees_what_the_portal_does_on_its_own(client_for):
    page = client_for(Role.BOARD).get("/automations").text
    assert "Built in" in page
    for name in ("Weekly todo email", "Inferred todos", "Note before each board meeting"):
        assert name in page


def test_each_card_says_what_it_does_from_the_settings(db, client_for):
    c = client_for(Role.BOARD)
    weekly = _row(db, "weekly_email")
    page = c.get(f"/automations/{weekly.id}").text
    assert "Every Monday from 7 AM, email each board member and management" in page
    assert "calendar duties due in the next 21 days" in page
    assert "It never emails homeowners" in page
    assert "Try it on recent mail" not in page
    brief = _row(db, "meeting_brief")
    assert brief.status == auto.OFF  # off unless a board turns it on


def test_pausing_the_weekly_email_stops_it_and_turning_it_on_starts_it(db, client_for):
    c = client_for(Role.BOARD)
    weekly = _row(db, "weekly_email")
    assert c.post_form(f"/automations/{weekly.id}/paused").status_code == 303
    assert _own(db)["weekly_review_enabled"] is False
    assert get_settings().weekly_review_enabled is False
    assert wr.run_if_due(db, now=MONDAY) == 0
    db.refresh(weekly)
    assert weekly.status == auto.PAUSED
    assert c.post_form(f"/automations/{weekly.id}/on").status_code == 303
    assert get_settings().weekly_review_enabled is True


def test_rewriting_the_words_changes_the_day_and_time(db, client_for, answer):
    f = answer({"weekly_review_day": "thursday", "weekly_review_hour": 9,
                "weekly_review_lookahead_days": 21, "weekly_review_meeting_days": 14})  # fmt: skip
    c = client_for(Role.BOARD)
    weekly = _row(db, "weekly_email")
    words = "Every Thursday at 9 AM, email the board and management their todos for the week."
    resp = c.post_form(f"/automations/{weekly.id}/words", {"wrote": words})
    assert resp.status_code == 303
    own = _own(db)
    assert own["weekly_review_day"] == "thursday" and own["weekly_review_hour"] == 9
    assert "weekly_review_lookahead_days" not in own  # unchanged values aren't written
    assert "now 7" in f.systems[0]  # the assistant is told the hour in force
    page = c.get(f"/automations/{weekly.id}").text
    assert "Every Thursday from 9 AM" in page and words in page
    s = get_settings()
    thursday = MONDAY + timedelta(days=3)
    assert s.weekly_review_day == "thursday"
    assert not wr.due_now(thursday.replace(hour=8))
    assert wr.due_now(thursday.replace(hour=9))


def test_words_it_cant_follow_change_nothing(db, client_for, answer):
    answer(
        understood=False, problem="It can't email homeowners; it emails the board and management."
    )
    c = client_for(Role.BOARD)
    weekly = _row(db, "weekly_email")
    words = {"wrote": "Every Monday, email every homeowner their todos."}
    page = c.post_form(f"/automations/{weekly.id}/words", words).text
    assert "It can&#39;t email homeowners" in page
    assert _own(db) == {}


def test_a_value_out_of_range_is_refused(db, client_for, answer):
    answer({"weekly_review_day": "monday", "weekly_review_hour": 7,
            "weekly_review_lookahead_days": 400, "weekly_review_meeting_days": 14})  # fmt: skip
    c = client_for(Role.BOARD)
    weekly = _row(db, "weekly_email")
    words = {"wrote": "List calendar duties for the next 400 days, every Monday."}
    page = c.post_form(f"/automations/{weekly.id}/words", words).text
    assert "a whole number from 7 to 90" in page
    assert _own(db) == {}


def test_pausing_inferred_todos_leaves_calendar_duties_only(db, client_for, monkeypatch):
    c = client_for(Role.BOARD)
    inferred = _row(db, "inferred_todos")
    assert c.post_form(f"/automations/{inferred.id}/paused").status_code == 303
    assert get_settings().inferred_todos_enabled is False
    auds = wr.audiences(db, MONDAY)
    assert all(not a.docs and not a.suggested for a in auds)
    board = next(a for a in auds if a.name == "board")
    assert wr.homeowner_rule(board) == ""

    from app import worker
    from app.services import action_items

    called = []
    monkeypatch.setattr(action_items, "read_minutes", lambda db: called.append(1))
    worker.maybe_read_minutes(db)
    assert called == []


def test_turning_on_the_note_before_meetings(db, client_for):
    c = client_for(Role.BOARD)
    brief = _row(db, "meeting_brief")
    assert get_settings().meeting_brief_enabled is False
    assert c.post_form(f"/automations/{brief.id}/on").status_code == 303
    assert get_settings().meeting_brief_enabled is True


def test_management_sees_them_but_only_the_board_changes_them(db, client_for, answer):
    answer({"weekly_review_day": "friday", "weekly_review_hour": 7,
            "weekly_review_lookahead_days": 21, "weekly_review_meeting_days": 14})  # fmt: skip
    c = client_for(Role.MANAGEMENT, "m@example.com")
    weekly = _row(db, "weekly_email")
    page = c.get(f"/automations/{weekly.id}").text
    assert "Only the board can change this one." in page and "Pause" not in page
    assert c.post_form(f"/automations/{weekly.id}/paused").status_code == 403
    words = c.post_form(f"/automations/{weekly.id}/words", {"wrote": "Every Friday, please."})
    assert words.status_code == 403
    assert _own(db) == {}


def test_homeowners_never_see_them(client_for):
    assert client_for(Role.HOMEOWNER).get("/automations").status_code == 403


def test_starters_watch_no_mail(db):
    starters.ensure(db)
    db.commit()
    assert auto.watched_senders(db) == frozenset()


def test_the_duties_page_names_only_the_automations_that_are_on(db, client_for):
    c = client_for(Role.BOARD)
    page = c.get("/duties").text
    assert "Weekly todo email</a>, which emails people the duties due soon" in page
    assert "Inferred todos</a>, which suggests action items" in page
    assert "Monday" not in page.split("coming-up")[0]  # no schedule baked into the text

    for key in ("weekly_email", "inferred_todos"):
        assert c.post_form(f"/automations/{_row(db, key).id}/paused").status_code == 303
    page = c.get("/duties").text
    assert "Weekly todo email" not in page and "Inferred todos" not in page
    assert "No automation works from this calendar right now" in page

    # One the board wrote itself, on a schedule, that reads the calendar.
    db.add(
        Automation(
            name="Friday duty check", wrote="Each Friday email the board what's due.",
            senders=[], test="", note_ask="", action="scheduled", status=auto.ON,
            trigger="schedule", schedule={"every": "week", "day": "Friday", "hour": 9},
            reads=["calendar_todos"], does=["email"], recipients=["board"],
        )
    )  # fmt: skip
    db.commit()
    page = c.get("/duties").text
    assert "Friday duty check</a>, which reads it" in page
    assert "No automation works" not in page

    # Management sees the same names, linked, since it may read automations too.
    assert "Friday duty check" in client_for(Role.MANAGEMENT).get("/duties").text
