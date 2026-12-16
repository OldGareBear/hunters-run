"""The monthly newsletter: a recipe that starts itself on its due date, writes the issue
from the portal's own sources, marks what might touch someone's privacy, and emails the
draft to the duty's own board members only."""

from datetime import UTC, date, datetime, time

import pytest
from sqlalchemy import select

from app.models import (
    EMBEDDING_DIM,
    AuditLog,
    Document,
    DocumentAccess,
    DocumentChunk,
    Duty,
    DutyInstance,
    EmailMessage,
    Event,
    HeadStart,
    HeadStartItem,
    HunterNote,
)
from app.permissions import Role
from app.services import duties, duty_automations
from app.services.helpers import newsletter, runs
from app.services.weekly_review import ModelReply

TODAY = date(2026, 12, 6)


def _doc(db, title, text, roles, when):
    doc = Document(
        title=title,
        filename=f"{title}.pdf",
        content_type="application/pdf",
        size_bytes=1,
        sha256="b" * 64,
        storage_key=f"k/{title}",
        status="ready",
        doc_date=when,
        sorted_by="model",
        access=[DocumentAccess(role=r.value) for r in roles],
    )
    doc.chunks = [DocumentChunk(ordinal=0, page=1, text=text, embedding=[0.0] * EMBEDDING_DIM)]
    db.add(doc)
    db.commit()
    return doc


def _story(title, body, *sources):
    return {"title": title, "body": body, "sources": list(sources)}


class FakeModel:
    def __init__(self, answer=None):
        self.answer, self.calls = answer, []

    def ask(self, *, model, system, prompt, schema):
        self.calls.append({"system": system, "prompt": prompt})
        answer = self.answer or default_answer(prompt)
        return ModelReply(answer, model=model, input_tokens=9_000, output_tokens=1_500)


def _id(prompt, title):
    """The id the prompt gave the source with this title."""
    for line in prompt.splitlines():
        if line.startswith("<source") and f'title="{title}"' in line:
            return line.split('id="')[1].split('"')[0]
    raise AssertionError(f"{title} not in the prompt")


def default_answer(prompt):
    budget = _id(prompt, "2027 Budget as adopted")
    minutes = _id(prompt, "November board minutes")
    return {
        "headline": "A budget for 2027 and a party on the green",
        "intro": "Welcome to December. Here's what's new around Hunters Run.",
        "community": [
            _story("Holiday party", "Join your neighbors on the green.", "S2"),
            _story("Made up", "This rests on nothing.", "S99"),
        ],
        "board": [
            _story("The 2027 budget", "The board adopted next year's budget.", budget),
            _story("Paving", "The board is collecting paving quotes.", minutes),
            _story(
                "A reminder",
                "Pat Owner at Unit 12 has a violation for a fence.",
                minutes,
                budget,
            ),
        ],
        "good_to_know": [],
    }


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr(duties, "local_today", lambda: TODAY)


@pytest.fixture
def board(make_user):
    return make_user(Role.BOARD, "gary@example.com", name="Gary Board")


@pytest.fixture
def community(db, board, make_user):
    make_user(Role.BOARD, "other@example.com", name="Other Board")
    make_user(Role.HOMEOWNER, "pat@example.com", name="Pat Owner")
    db.add_all(
        [
            Event(
                title="Open board meeting",
                kind="board_meeting",
                location="the clubhouse",
                starts_on=date(2026, 11, 10),  # the second Tuesday
                start_time=time(19, 0),
                end_time=time(20, 30),
                repeat="monthly_weekday",
                skipped=[],
            ),
            Event(
                title="Holiday party",
                kind="special_event",
                location="the green",
                starts_on=date(2026, 12, 13),
                start_time=time(15, 0),
                repeat="none",
                skipped=[],
            ),
            HunterNote(title="Snow", body="Plowing starts at two inches.", audience="everyone"),
            HunterNote(title="Board only", body="A private matter.", audience="board"),
        ]
    )
    db.commit()
    _doc(
        db,
        "2027 Budget as adopted",
        "Operating budget 2027",
        (Role.BOARD, Role.MANAGEMENT, Role.HOMEOWNER),
        date(2026, 12, 1),
    )
    _doc(db, "November board minutes", "Paving quotes.", (Role.BOARD,), date(2026, 11, 10))
    _doc(db, "Manager memo", "Management only.", (Role.MANAGEMENT,), date(2026, 11, 20))


@pytest.fixture
def duty(db, board, community):
    fields = duties.parse_fields(
        title="Hunters Run Happenings",
        details="",
        owners=board.email,
        first_due="2026-12-01",
        repeat="monthly",
        hard_deadline="",
    )
    d = duties.save(db, fields, by=board)
    duty_automations.set_skill(db, d, skill_key="newsletter", note="", by=board)
    db.commit()
    return d


def _run_due(db, model=None, on=TODAY):
    ids = duty_automations.start_due(db, on)
    return [runs.run(db, i, model=model or FakeModel()) for i in ids]


def test_it_starts_itself_and_backfills_a_month_just_begun(db, duty):
    assert duty.tracked_from == TODAY  # added today, so December isn't overdue...
    (h,) = _run_due(db)
    assert h.due == date(2026, 12, 1) and h.status == "ready"  # ...but its issue is written
    assert h.started_by_id is None
    assert duty_automations.start_due(db, TODAY) == []  # once per due date
    log = db.scalar(select(AuditLog).where(AuditLog.action == "head_start.started"))
    assert log.details["automatic"] is True


def test_the_draft_goes_only_to_the_dutys_people(db, duty):
    (h,) = _run_due(db)
    page, email = h.items
    assert page.kind == "page" and email.kind == "email"
    assert email.status == "sent" and email.decided_by_id is None
    assert email.data["sent_to"] == ["Gary Board"]
    sent = db.scalars(select(EmailMessage)).all()
    assert [m.to_email for m in sent] == ["gary@example.com"]
    assert sent[0].subject == "Draft: Hunters Run Happenings, December 2026"
    assert "The 2027 budget" in sent[0].html_body
    assert "Read it in the portal" in sent[0].text_body
    assert "It hasn't gone to owners" in sent[0].text_body
    assert f"/duties/head-start/items/{page.id}/page" in sent[0].text_body
    assert f"/duties/head-start/items/{page.id}/print" in sent[0].text_body
    assert "printable version" in sent[0].html_body
    assert "left out" not in sent[0].html_body and "left out" not in sent[0].text_body


def test_dates_come_from_the_calendar_and_stories_from_sources(db, duty):
    (h,) = _run_due(db)
    issue = h.items[0].data
    assert issue["month"] == "December 2026"
    assert issue["next_meeting"]["day"] == "Tuesday, December 8"
    assert issue["next_meeting"]["time"].startswith("7")
    days = [e["day"] for e in issue["coming_up"]]
    assert days[:2] == ["Tuesday, December 8", "Sunday, December 13"]
    titles = [s["title"] for sec in issue["sections"] for s in sec["stories"]]
    assert "Made up" not in titles  # cites no real source: dropped
    assert "held_back" not in issue


def test_privacy_and_board_material_are_marked_to_check(db, duty):
    (h,) = _run_due(db)
    stories = {s["title"]: s for sec in h.items[0].data["sections"] for s in sec["stories"]}
    assert stories["The 2027 budget"]["checks"] == []
    assert stories["Paving"]["checks"] == [newsletter.CHECK_BOARD_ONLY]
    checks = " ".join(stories["A reminder"]["checks"])
    assert "Names a resident" in checks and "unit, lot or house number" in checks
    assert '"violation"' in checks
    assert "2 marked to check" in h.summary


def test_what_hunter_reads(db, duty):
    model = FakeModel()
    _run_due(db, model)
    prompt = model.calls[0]["prompt"]
    assert 'audience="board" title="November board minutes"' in prompt
    assert 'audience="everyone" title="2027 Budget as adopted"' in prompt
    assert "Plowing starts" in prompt and "A private matter" not in prompt
    assert "Manager memo" not in prompt  # management's own material isn't the board's
    assert "Holiday party" in prompt


def test_finished_duties_carry_the_day_they_were_marked_done(db, duty, board):
    gutters = duties.save(
        db,
        duties.parse_fields(
            title="Gutter cleaning",
            details="",
            owners=board.email,
            first_due="2026-12-04",
            repeat="none",
            hard_deadline="",
        ),
        by=board,
    )
    db.flush()
    db.add(
        DutyInstance(
            duty_id=gutters.id,
            due=date(2026, 12, 4),
            completed_at=datetime(2026, 11, 27, 15, 0, tzinfo=UTC),  # done early
            completed_by_id=board.id,
        )
    )
    db.commit()
    model = FakeModel()
    _run_due(db, model)
    prompt = model.calls[0]["prompt"]
    assert "marked done 2026-11-27: Gutter cleaning (was due 2026-12-04)" in prompt


def test_not_before_its_day_nor_long_after_nor_once_done(db, duty, board):
    assert duty_automations.start_due(db, date(2026, 11, 30)) == []
    assert duty_automations.start_due(db, date(2026, 12, 20)) == []  # past the catch-up
    db.add(DutyInstance(duty_id=duty.id, due=date(2026, 12, 1), completed_by_id=board.id))
    db.commit()
    assert duty_automations.start_due(db, TODAY) == []
    (h,) = _run_due(db, on=date(2027, 1, 1))
    assert h.due == date(2027, 1, 1)


def test_each_hoa_names_its_own(db, duty, monkeypatch):
    from app.config import get_settings

    assert newsletter.issue_name(duty) == "Hunters Run Happenings"
    duty.title = ""
    assert newsletter.issue_name(duty) == f"{get_settings().hoa_name} Happenings"


def test_other_recipes_wait_for_a_press(db, duty):
    duty_automations.set_skill(db, duty, skill_key="budget", note="", by=None)
    db.commit()
    assert duty_automations.start_due(db, TODAY) == []


def test_with_nobody_on_the_board_to_send_to_it_waits(db, duty, make_user):
    make_user(Role.MANAGEMENT, "mgr@example.com", name="Mona Manager")
    duty.owners = ["mgr@example.com"]  # a manager isn't sent board material
    db.commit()
    (h,) = _run_due(db)
    email = next(i for i in h.items if i.kind == "email")
    assert email.status == "proposed"
    assert db.scalars(select(EmailMessage)).all() == []
    assert "waits here" in h.summary


def test_an_office_or_the_board_can_be_the_dutys_people(db, duty):
    duty.owners = ["board"]
    db.commit()
    (h,) = _run_due(db)
    sent = sorted(m.to_email for m in db.scalars(select(EmailMessage)))
    assert sent == ["gary@example.com", "other@example.com"]


def test_the_worker_starts_and_runs_it(db, duty, monkeypatch):
    from app import worker

    monkeypatch.setattr(runs, "get_model", lambda: FakeModel())
    worker.maybe_start_head_starts(db)
    h = db.scalar(select(HeadStart))
    assert h.status == "ready"
    worker.maybe_start_head_starts(db)
    assert len(db.scalars(select(HeadStart)).all()) == 1


def test_the_board_reads_the_issue_and_owners_cant(client_for, db, duty, monkeypatch):
    monkeypatch.setattr(runs, "get_model", lambda: FakeModel())
    c = client_for(Role.BOARD, "reader@example.com")
    page = c.get(f"/duties/{duty.id}").text
    assert "Write this month&#39;s newsletter" in page
    assert "Its email goes only to Gary Board" in page
    assert "the one due Dec 1, 2026" in page
    _run_due(db)
    page = c.get(f"/duties/{duty.id}").text
    assert "Read the issue" in page and "Sent to Gary Board by Hunter" in page
    item = db.scalar(select(HeadStartItem).where(HeadStartItem.kind == "page"))
    issue = c.get(f"/duties/head-start/items/{item.id}/page")
    assert issue.status_code == 200
    assert "Hunters Run Happenings" in issue.text and "Next open meeting" in issue.text
    assert "Tuesday, December 8" in issue.text and "(board only)" in issue.text
    assert "2 stories are marked to check" in issue.text
    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    assert owner.get(f"/duties/head-start/items/{item.id}/page").status_code == 403
    mgr = client_for(Role.MANAGEMENT, "m2@example.com")
    assert mgr.get(f"/duties/head-start/items/{item.id}/page").status_code == 403


def test_the_issue_has_a_printable_version(client_for, db, duty, monkeypatch):
    monkeypatch.setattr(runs, "get_model", lambda: FakeModel())
    c = client_for(Role.BOARD, "reader@example.com")
    _run_due(db)
    item = db.scalar(select(HeadStartItem).where(HeadStartItem.kind == "page"))
    assert (
        f"/duties/head-start/items/{item.id}/print"
        in c.get(f"/duties/head-start/items/{item.id}/page").text
    )
    sheet = c.get(f"/duties/head-start/items/{item.id}/print")
    assert sheet.status_code == 200
    text = sheet.text
    assert "Hunters Run Happenings" in text and "December 2026" in text
    assert "Next open meeting" in text and "Tuesday, December 8" in text
    assert "The 2027 budget" in text and "Coming up" in text
    assert "newsletter-print.css" in text and "data-print" in text
    # Paper is for owners: none of the board's notes, sources or the draft bar.
    assert "(board only)" not in text and "marked to check" not in text and "From:" not in text
    assert "nl-checks" not in text and 'class="site-menu"' not in text
    assert "style=" not in text and "onclick" not in text  # the portal's CSP
    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    assert owner.get(f"/duties/head-start/items/{item.id}/print").status_code == 403
    assert c.get("/duties/head-start/items/999999/print").status_code == 404


def test_the_prompt_keeps_out_back_office_steps_and_what_was_left_out():
    prompt = " ".join(newsletter.SYSTEM_PROMPT.split())
    assert "back-office" in prompt and "entering figures" in prompt
    assert "late November" in prompt  # a duty's marked-done day isn't the day of the work
    assert "Don't mention in the issue that anything was left out" in prompt
    assert "held_back" not in newsletter.schema()["properties"]


def test_a_board_member_can_send_a_waiting_draft_by_hand(client_for, db, duty, monkeypatch):
    from app.usecases import head_starts as hs
    from app.usecases.base import Actor

    duty.owners = ["nobody@example.com"]
    db.commit()
    (h,) = _run_due(db)
    email = next(i for i in h.items if i.kind == "email")
    duty.owners = ["gary@example.com"]
    db.commit()
    board = db.scalar(select(Duty)).created_by_id
    from app.models import User

    done = hs.send_email(
        db, Actor(db.get(User, board)), email.id, subject="December", body="Have a look."
    )
    assert done.message == "Sent to Gary Board (1 person)."
    assert [m.to_email for m in db.scalars(select(EmailMessage))] == ["gary@example.com"]
