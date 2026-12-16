"""Automations tied to a duty: the duty is the what, the automation the how.

A duty's head start is an automation that uses a skill, starts on its trigger (days
before each due date, a step of the job marked done, or only Run now), runs once per due
date, and keeps each run's packet. The budget and the newsletter behave as they did when
they were recipes on the duty (tests/test_head_starts.py, tests/test_newsletter.py).
"""

from datetime import date

import pytest
from sqlalchemy import select

from app.models import AuditLog, Automation, Duty, HeadStart, HeadStartItem
from app.permissions import Role
from app.services import duties, duty_automations, duty_triggers
from app.services.duty_triggers import TriggerError
from app.usecases import automations as auto_cases
from app.usecases import duty_steps
from app.usecases import head_starts as hs
from app.usecases.base import Actor, NotFound, UseCaseError


@pytest.fixture
def board(make_user):
    return make_user(Role.BOARD, "treasurer@example.com", name="Terry Treasurer")


def _duty(db, board, title, first_due, repeat):
    fields = duties.parse_fields(
        title=title,
        details="",
        owners=board.email,
        first_due=first_due,
        repeat=repeat,
        hard_deadline="",
    )
    return duties.save(db, fields, by=board)


@pytest.fixture
def budget(db, board):
    d = _duty(db, board, "Adopt the budget", "2027-12-01", "yearly")
    db.commit()
    return d


@pytest.fixture
def newsletter(db, board):
    d = _duty(db, board, "Monthly newsletter", "2026-12-01", "monthly")
    db.commit()
    return d


def _runs(db, auto=None):
    q = select(HeadStart).order_by(HeadStart.id)
    if auto is not None:
        q = q.where(HeadStart.automation_id == auto.id)
    return list(db.scalars(q))


# --- Triggers, as plain rules ---------------------------------------------------------------


def test_a_trigger_is_checked_and_normalized():
    assert duty_triggers.check({"on": "run_now", "days": 3}) == {"on": "run_now"}
    assert duty_triggers.check({"on": "due", "days": "21"}) == {"on": "due", "days": 21}
    assert duty_triggers.check({"on": "step_done", "step": "7"}) == {"on": "step_done", "step": 7}
    for bad in ({}, {"on": "due", "days": "soon"}, {"on": "due", "days": 400},
                {"on": "step_done"}, {"on": "hourly"}):  # fmt: skip
        with pytest.raises(TriggerError):
            duty_triggers.check(bad)


def test_a_trigger_in_plain_words():
    say = duty_triggers.describe
    assert say({"on": "due", "days": 0}) == "On each due date"
    assert say({"on": "due", "days": 21}) == "3 weeks before each due date"
    assert say({"on": "due", "days": 1}) == "1 day before each due date"
    assert "after" in say({"on": "due", "days": -2})
    assert (
        say({"on": "step_done", "step": 3}, "Collect bids") == 'When "Collect bids" is marked done'
    )
    assert "asks for it" in say({"on": "run_now"})


# --- Setting one up on a duty --------------------------------------------------------------


def test_a_skill_on_a_duty_is_an_automation_with_the_skills_defaults(db, board, budget, newsletter):
    b = duty_automations.set_skill(db, budget, skill_key="budget", note="Flat dues", by=board)
    n = duty_automations.set_skill(db, newsletter, skill_key="newsletter", note="", by=board)
    db.commit()
    assert (b.trigger, b.action, b.duty_id, b.skill) == ("duty", "duty", budget.id, "budget")
    assert (b.schedule, b.mode, b.recipients, b.ask) == ({"on": "run_now"}, "ready", ["board"],
                                                          "Flat dues")  # fmt: skip
    assert (n.schedule, n.mode, n.recipients) == ({"on": "due", "days": 0}, "do", ["duty"])
    assert duty_automations.sends_itself(n) and not duty_automations.sends_itself(b)
    # Changing the note keeps the same automation, and its runs with it.
    again = duty_automations.set_skill(db, budget, skill_key="budget", note="Raise 3%", by=board)
    assert again.id == b.id and again.ask == "Raise 3%"
    # Nothing turns it off; choosing the skill again turns it back on.
    duty_automations.set_skill(db, budget, skill_key="", note="", by=board)
    assert b.status == "off" and duty_automations.skill_automation(db, budget.id) is None
    assert duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board).id == b.id
    assert b.status == "on"


def test_the_board_sets_when_it_starts(db, board, budget):
    duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board)
    db.commit()
    done = hs.set_trigger(db, Actor(board), budget.id, trigger={"on": "due", "days": "21"})
    assert "3 weeks before each due date" in done.message
    auto = duty_automations.skill_automation(db, budget.id)
    assert auto.schedule == {"on": "due", "days": 21}
    other = _duty(db, board, "Pool opening", "2027-05-01", "yearly")
    db.commit()
    with pytest.raises(UseCaseError, match="one of its job's steps"):
        hs.set_trigger(db, Actor(board), budget.id, trigger={"on": "step_done", "step": other.id})


def test_the_duty_page_view_names_its_skill_and_steps(db, board, budget):
    duty_steps.add_step(db, Actor(board), budget.id, title="Collect bids", days=30)
    view = hs.help_for(db, Actor(board), budget.id)
    assert view.automation is None and {s.key for s in view.skills} == {"budget", "newsletter"}
    hs.set_skill(db, Actor(board), budget.id, skill="budget", note="Flat dues")
    view = hs.help_for(db, Actor(board), budget.id)
    assert view.automation.skill.key == "budget" and view.automation.note == "Flat dues"
    assert "leave it ready for a board member to send" in view.automation.sentence
    assert [s.title for s in view.steps] == ["Adopt the budget", "Collect bids"]


# --- Starting runs --------------------------------------------------------------------------


def test_days_before_starts_once_per_due_date(db, board, budget):
    auto = duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board)
    duty_automations.set_trigger(db, auto, {"on": "due", "days": 21})
    db.commit()
    assert duty_automations.start_due(db, date(2027, 11, 9)) == []
    (first,) = duty_automations.start_due(db, date(2027, 11, 10))
    assert db.get(HeadStart, first).due == date(2027, 12, 1)
    assert db.get(HeadStart, first).automation_id == auto.id
    assert duty_automations.start_due(db, date(2027, 11, 11)) == []  # once per due date
    log = db.scalar(select(AuditLog).where(AuditLog.action == "head_start.started"))
    assert log.details["automatic"] is True and log.details["trigger"] == "due"


def test_run_now_only_never_starts_itself_and_paused_ones_wait(db, board, budget, newsletter):
    duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board)
    n = duty_automations.set_skill(db, newsletter, skill_key="newsletter", note="", by=board)
    n.status = "paused"
    db.commit()
    assert duty_automations.start_due(db, date(2026, 12, 1)) == []
    assert duty_automations.start_due(db, date(2027, 12, 1)) == []


def test_a_step_marked_done_starts_its_jobs_automation(db, board, budget):
    step_id = duty_steps.add_step(db, Actor(board), budget.id, title="Collect bids", days=30).id
    step = db.get(Duty, step_id)
    auto = duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board)
    duty_automations.set_trigger(db, auto, {"on": "step_done", "step": step.id})
    db.commit()
    step_due = date(2027, 11, 1)  # 30 days before the 2027 deadline
    duties.mark_done(db, step, step_due, by=board, today=step_due)
    db.commit()
    (run,) = _runs(db, auto)
    assert run.due == date(2027, 12, 1) and run.status == "waiting" and run.started_by_id is None
    # Marking it again, or the job's other dates, doesn't start it twice.
    duties.mark_not_done(db, step, step_due)
    duties.mark_done(db, step, step_due, by=board, today=step_due)
    db.commit()
    assert len(_runs(db, auto)) == 1


def test_marking_another_duty_done_starts_nothing(db, board, budget, newsletter):
    auto = duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board)
    duty_automations.set_trigger(db, auto, {"on": "step_done", "step": budget.id})
    db.commit()
    duties.mark_done(db, newsletter, date(2027, 1, 1), by=board, today=date(2027, 1, 1))
    db.commit()
    assert _runs(db) == []


def test_run_now_uses_the_automation_and_its_note(db, board, budget):
    hs.set_skill(db, Actor(board), budget.id, skill="budget", note="Flat dues")
    hs.start(db, Actor(board), budget.id, change="Hold landscaping")
    (run,) = _runs(db)
    auto = duty_automations.skill_automation(db, budget.id)
    assert run.automation_id == auto.id and run.recipe == "budget"
    assert run.note.startswith("Flat dues") and "Hold landscaping" in run.note
    assert run.started_by_id == board.id


def test_do_it_for_us_counts_down_its_approvals(db, board, newsletter):
    auto = duty_automations.set_skill(db, newsletter, skill_key="newsletter", note="", by=board)
    auto.approvals_left = 1
    run = duty_automations.start(db, auto, date(2026, 12, 1), by=board)
    run.status = "ready"
    item = HeadStartItem(head_start=run, kind="email", title="Draft", subject="December",
                         body="Hello", audience="duty", data={}, status="proposed")  # fmt: skip
    db.add(item)
    db.commit()
    assert not duty_automations.sends_itself(auto)
    hs.send_email(db, Actor(board), item.id, subject="December", body="Hello")
    assert auto.approvals_left == 0 and duty_automations.sends_itself(auto)


# --- On the Automations page ----------------------------------------------------------------


def test_only_the_board_sees_a_dutys_automation(db, board, budget, make_user):
    auto = duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board)
    db.commit()
    mine = {a.id: a for a in auto_cases.everything(db, Actor(board))}
    assert mine[auto.id].duty_id == budget.id and mine[auto.id].duty_title == "Adopt the budget"
    assert (
        "Hunter will draft next year's budget"
        in auto_cases.one(db, Actor(board), auto.id).does_words
    )
    manager = make_user(Role.MANAGEMENT, "mgr@example.com")
    assert auto.id not in {a.id for a in auto_cases.everything(db, Actor(manager))}
    with pytest.raises(NotFound):
        auto_cases.one(db, Actor(manager), auto.id)


def test_its_words_and_tries_live_on_its_duty(db, board, budget):
    auto = duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board)
    db.commit()
    for call in (
        lambda: auto_cases.rewrite(db, Actor(board), auto.id, wrote="Something else"),
        lambda: auto_cases.try_it(db, Actor(board), auto.id),
        lambda: auto_cases.preview(db, Actor(board), auto.id),
    ):
        with pytest.raises(UseCaseError, match="duty's page"):
            call()
    auto_cases.set_status(db, Actor(board), auto.id, status="paused")
    assert auto.status == "paused"


def test_deleting_its_duty_pauses_it(db, board, budget):
    auto = duty_automations.set_skill(db, budget, skill_key="budget", note="", by=board)
    db.commit()
    duty_steps.delete_duty(db, Actor(board), budget.id)
    db.expire_all()
    auto = db.get(Automation, auto.id)
    assert auto.status == "paused" and "Adopt the budget" in auto.wrote
    with pytest.raises(UseCaseError, match="deleted"):
        auto_cases.set_status(db, Actor(board), auto.id, status="on")


# --- The migration --------------------------------------------------------------------------


def _migration():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "migrations/versions/0049_duty_automations.py"
    spec = importlib.util.spec_from_file_location("m0049", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_moves_each_dutys_recipe_onto_an_automation(db, board, budget, newsletter):
    """Migration 0049's data step, on the tables as they are (SQLite can't run every
    migration from the start; the schema step only adds columns)."""
    from app import db as app_db

    newsletter.helper_recipe, newsletter.helper_note = "newsletter", "Keep it short"
    budget.helper_recipe, budget.helper_note = "budget", "Flat dues"
    gutters = _duty(db, board, "Gutters", "2027-04-01", "yearly")
    gutters.helper_recipe = "nothing we have"
    db.add(HeadStart(duty_id=newsletter.id, due=date(2026, 12, 1), recipe="newsletter",
                     status="ready"))  # fmt: skip
    db.commit()
    migration = _migration()
    with app_db.get_engine().begin() as conn:
        migration.move_recipes(conn)
    db.expire_all()
    news = duty_automations.skill_automation(db, newsletter.id)
    bud = duty_automations.skill_automation(db, budget.id)
    assert duty_automations.skill_automation(db, gutters.id) is None
    assert (news.trigger, news.action, news.status, news.skill) == ("duty", "duty", "on",
                                                                    "newsletter")  # fmt: skip
    assert news.schedule == {"on": "due", "days": 0} and news.mode == "do"
    assert news.recipients == ["duty"] and news.approvals_left == 0
    assert news.ask == "Keep it short" and duty_automations.sends_itself(news)
    assert bud.schedule == {"on": "run_now"} and bud.mode == "ready"
    assert bud.recipients == ["board"] and bud.ask == "Flat dues"
    assert news.community_id == newsletter.community_id
    (run,) = _runs(db)
    assert run.automation_id == news.id
    # So December's issue, already written, isn't written again.
    assert duty_automations.start_due(db, date(2026, 12, 3)) == []
    with app_db.get_engine().begin() as conn:
        migration.move_back(conn)
    db.expire_all()
    assert db.scalars(select(Automation).where(Automation.trigger == "duty")).all() == []
    assert db.get(Duty, newsletter.id).helper_recipe == "newsletter"


def test_the_duty_page_sets_when_hunter_starts(client_for, db):
    c = client_for(Role.BOARD, "board@example.com")
    duty = Duty(title="Adopt the budget", owners=["board"], first_due=date(2027, 12, 1),
                repeat="yearly")  # fmt: skip
    db.add(duty)
    db.commit()
    assert "When Hunter starts it" not in c.get(f"/duties/{duty.id}").text
    c.post_form(f"/duties/{duty.id}/helper", {"recipe": "budget", "note": ""})
    page = c.get(f"/duties/{duty.id}").text
    assert "When Hunter starts it" in page and "asks for it on the duty" in page
    resp = c.post_form(f"/duties/{duty.id}/helper/when", {"on": "due", "days": "14"})
    assert resp.status_code == 303
    page = c.get(f"/duties/{duty.id}").text
    assert "2 weeks before each due date" in page
    auto = duty_automations.skill_automation(db, duty.id)
    assert f"/automations/{auto.id}" not in page  # not paused, so no pointer there
    shown = c.get(f"/automations/{auto.id}").text
    assert "Adopt the budget" in shown and "2 weeks before each due date" in shown
