"""Owners' feedback on management: the owners' page, who may read it, and the board's
summary, only in weeks with a board meeting. The assistant is faked; every note here is
made up."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.email.outbox import render
from app.models import BoardMeeting, Duty, EmailMessage, Event, ManagementFeedback
from app.permissions import Role
from app.services import management_feedback as mf
from app.services import weekly_review as wr
from app.services.reservations import tz

MONDAY = datetime(2027, 3, 1, 9, tzinfo=tz())  # a Monday
TODAY = MONDAY.date()
THURSDAY_EVENING = datetime(2027, 3, 4, 19, tzinfo=tz())
_ids = itertools.count(1)

RUDE = "Those clowns are useless idiots and should all be fired."
SLOW = "I asked about my gutter on Feb 2 and heard nothing for nine days."


def _meeting(db, starts_at=THURSDAY_EVENING, **kw) -> BoardMeeting:
    row = BoardMeeting(
        key=f"m{next(_ids)}@x|{starts_at:%Y%m%dT%H%M%SZ}",
        title="Board meeting",
        starts_at=starts_at.astimezone(UTC),
        ends_at=(starts_at + timedelta(hours=1)).astimezone(UTC),
        **kw,
    )
    db.add(row)
    db.commit()
    return row


def _note(db, user, body, *, days_ago=2) -> ManagementFeedback:
    row = ManagementFeedback(
        author_id=user.id, body=body, created_at=MONDAY.astimezone(UTC) - timedelta(days=days_ago)
    )
    db.add(row)
    db.commit()
    return row


def _mails(db) -> dict[str, EmailMessage]:
    rows = db.scalars(select(EmailMessage).where(EmailMessage.kind == "weekly"))
    return {m.to_email: m for m in rows}


class Fake:
    """Answers the feedback summary with `answer(prompt)`; the review itself finds nothing."""

    def __init__(self, answer):
        self.answer = answer
        self.prompts: list[str] = []

    def review(self, *, system, prompt, schema=None):
        if "feedback owners left" in system:
            self.prompts.append(prompt)
            return wr.ModelReply(self.answer(prompt), model="claude-test")
        return wr.ModelReply({"actions": []}, model="claude-test")


def _id(prompt: str, text: str) -> str:
    """The id the prompt gives the note that says `text`."""
    head = prompt.split(text, 1)[0].rsplit("<note ", 1)[1]
    return head.split('id="', 1)[1].split('"', 1)[0]


@pytest.fixture
def people(make_user):
    return {
        "board": make_user(Role.BOARD, "b1@example.com", name="Bea Board"),
        "admin": make_user(Role.ADMIN, "a1@example.com", name="Ada Admin"),
        "mgmt": make_user(Role.MANAGEMENT, "m@example.com"),
        "owner": make_user(Role.HOMEOWNER, "o@example.com", name="Olive Owner"),
        "owner2": make_user(Role.HOMEOWNER, "o2@example.com", name="Otto Owner"),
    }


@pytest.fixture
def fake(monkeypatch):
    def install(answer):
        f = Fake(answer)
        monkeypatch.setattr(wr, "get_reviewer", lambda: f)
        return f

    return install


def _themes(prompt):
    return {
        "themes": [
            {"topic": "Slow replies", "summary": "One owner said a gutter request waited "
             "nine days for a reply.", "note_ids": [_id(prompt, SLOW)]},
        ],
        "left_out": [{"note_id": _id(prompt, RUDE), "reason": "abusive"}],
    }  # fmt: skip


# --- The owners' page ------------------------------------------------------------------


def test_owners_read_what_the_page_is_for_and_leave_a_note(client_for, db):
    c = client_for(Role.HOMEOWNER)
    page = c.get("/feedback-on-management").text
    for words in (
        "acts as its business judgment dictates",
        "The board may not reply to you directly.",
        "doesn't reopen a decision or promise a different outcome",
        "The board may find that management acted reasonably.",
        "come to the open session of a board meeting",
        "Management doesn't.",
    ):
        assert words in page
    resp = c.post_form("/feedback-on-management", {"text": SLOW})
    assert resp.status_code == 303
    page = c.get("/feedback-on-management").text
    assert "The board will review your feedback." in page and "nine days" in page
    row = db.scalar(select(ManagementFeedback))
    assert row.author_id == c.user.id and row.reported_on is None


def test_the_page_names_the_next_open_meeting_and_never_a_board_only_one(client_for, db):
    from datetime import time

    _meeting(db, datetime.now(tz()) + timedelta(days=3))  # board-only
    c = client_for(Role.HOMEOWNER)
    assert "Meetings are on the" in c.get("/feedback-on-management").text
    day = datetime.now(tz()).date() + timedelta(days=10)
    db.add(Event(title="Open board meeting", kind="board_meeting", starts_on=day,
                 start_time=time(19, 0)))  # fmt: skip
    db.commit()
    assert (
        f"The next one is {day:%A, %B} {day.day} at 7 PM." in c.get("/feedback-on-management").text
    )


def test_ask_management_points_to_the_page(client_for):
    c = client_for(Role.HOMEOWNER)
    assert 'href="/feedback-on-management"' in c.get("/ask-management").text


def test_a_note_needs_words_and_has_a_weekly_limit(client_for, db, monkeypatch):
    monkeypatch.setattr(get_settings(), "management_feedback_per_week", 2)
    c = client_for(Role.HOMEOWNER)
    assert c.post_form("/feedback-on-management", {"text": "bad"}).status_code == 400
    for _ in range(2):
        assert c.post_form("/feedback-on-management", {"text": SLOW}).status_code == 303
    resp = c.post_form("/feedback-on-management", {"text": SLOW})
    assert resp.status_code == 400 and "next week" in resp.text
    assert len(db.scalars(select(ManagementFeedback)).all()) == 2


def test_management_can_neither_leave_nor_read_feedback(client_for):
    c = client_for(Role.MANAGEMENT)
    assert c.get("/feedback-on-management").status_code == 403
    assert c.get("/feedback-on-management/all").status_code == 403
    assert 'href="/feedback-on-management' not in c.get("/").text


def test_the_board_reads_every_note_with_who_wrote_it(client_for, db, people):
    _note(db, people["owner"], SLOW)
    c = client_for(Role.BOARD, "b2@example.com")
    page = c.get("/feedback-on-management/all").text
    assert "Olive Owner" in page and "nine days" in page and "Not in a board email yet" in page
    owner = client_for(Role.HOMEOWNER, "o3@example.com")
    assert owner.get("/feedback-on-management/all").status_code == 403


def test_turned_off_it_is_gone(client_for, monkeypatch):
    monkeypatch.setattr(get_settings(), "management_feedback_enabled", False)
    c = client_for(Role.HOMEOWNER)
    assert c.get("/feedback-on-management").status_code == 404
    assert 'href="/feedback-on-management"' not in c.get("/ask-management").text


# --- Which weeks -----------------------------------------------------------------------


def test_a_board_meeting_week_runs_until_the_next_review(db):
    assert mf.meeting_this_week(db, TODAY) is None
    _meeting(db, MONDAY + timedelta(days=8))  # next week's
    assert mf.meeting_this_week(db, TODAY) is None
    _meeting(db, MONDAY + timedelta(days=6))  # Sunday
    assert mf.meeting_this_week(db, TODAY).starts_at.date() == TODAY + timedelta(days=6)


def test_a_called_off_meeting_does_not_count(db):
    _meeting(db, status="cancelled")
    assert mf.meeting_this_week(db, TODAY) is None


# --- The board's summary ---------------------------------------------------------------


def test_board_meeting_week_summarises_feedback_for_the_board_only(db, people, fake):
    _meeting(db)
    _note(db, people["owner"], SLOW)
    _note(db, people["owner2"], RUDE)
    db.add(Duty(title="Gutters", owners=["management"], first_due=TODAY + timedelta(days=3)))
    db.commit()
    f = fake(_themes)
    wr.run_if_due(db, now=MONDAY)
    mails = _mails(db)
    # Every board member gets it, todos or not; management gets its usual email.
    managers = {"office@management.example", "m@example.com"}
    assert set(mails) == {"b1@example.com", "a1@example.com"} | managers
    board = mails["b1@example.com"]
    assert board.subject == "Board meeting Thursday: owners' feedback"
    for m in managers:
        assert mails[m].subject == "HOA Portal: This week: 1 todo for you"
        assert "feedback" not in mails[m].text_body.lower()

    # The assistant never learns who wrote a note.
    assert "Olive" not in f.prompts[0] and "o@example.com" not in f.prompts[0]

    p = wr.plan(db, now=MONDAY)  # nothing left to report, so nothing to summarize
    assert p.feedback.total == 0
    rows = {r.body: r for r in db.scalars(select(ManagementFeedback))}
    assert rows[SLOW].outcome == "summarized" and rows[RUDE].outcome == "abusive"
    assert rows[SLOW].reported_on == TODAY


def test_the_email_reads_as_a_board_meeting_week(db, people, fake):
    _meeting(db)
    _note(db, people["owner"], SLOW)
    _note(db, people["owner2"], RUDE)
    fake(_themes)
    p = wr.plan(db, now=MONDAY)
    by_email = {person.email: (person, acts) for person, acts in p.digests}
    person, acts = by_email["b1@example.com"]
    text, html = render("weekly_review", **wr.email_for(db, p, person, acts))
    assert "The board meets Thursday, March 4 at 7 PM." in text
    assert "Owners' feedback on management, for the meeting" in text
    assert "2 notes from 2 owners." in text
    assert "Slow replies (1 note)" in text
    assert "Left out of this summary: 1 abusive." in text
    assert "/feedback-on-management/all" in text and "Management doesn't get this." in text
    assert "clowns" not in text and "clowns" not in html
    assert "Mark done" not in text  # no todos this week

    m = wr.reader_for(people["mgmt"])
    ctx = wr.email_for(db, p, m, [])
    assert ctx["feedback"] is None and ctx["board_meeting"] is None


def test_feedback_waits_for_a_week_with_a_board_meeting(db, people, fake):
    _note(db, people["owner"], SLOW)
    f = fake(_themes)
    assert wr.run_if_due(db, now=MONDAY) == 0  # nothing else needs anyone
    assert f.prompts == [] and _mails(db) == {}
    assert db.scalar(select(ManagementFeedback)).reported_on is None


def test_a_meeting_week_without_feedback_still_says_so(db, people, fake):
    _meeting(db)
    db.add(Duty(title="Gutters", owners=["board"], first_due=TODAY + timedelta(days=3)))
    db.commit()
    fake(_themes)
    p = wr.plan(db, now=MONDAY)
    person, acts = next(d for d in p.digests if d[0].email == "b1@example.com")
    assert wr.subject_for(p, person, acts) == "Board meeting Thursday: 1 todo for you"
    text, _ = render("weekly_review", **wr.email_for(db, p, person, acts))
    assert "No owners have left feedback yet." in text
    assert "Read what owners wrote" not in text


def test_without_the_assistant_the_board_gets_a_count_never_the_text(db, people, monkeypatch):
    monkeypatch.setattr(wr, "get_reviewer", lambda: None)
    _meeting(db)
    _note(db, people["owner"], RUDE)
    p = wr.plan(db, now=MONDAY)
    person, acts = next(d for d in p.digests if d[0].email == "b1@example.com")
    text, html = render("weekly_review", **wr.email_for(db, p, person, acts))
    assert "1 note from 1 owner." in text and "couldn't be summarized" in text
    assert "clowns" not in text and "clowns" not in html


def test_the_summary_keeps_only_notes_it_was_given_each_once(db, people):
    a = _note(db, people["owner"], SLOW)
    b = _note(db, people["owner2"], RUDE)
    c = _note(db, people["owner2"], "The manager was kind and fixed it the same day.")
    data = {
        "themes": [
            {"topic": "Slow", "summary": "Slow reply, call 914-555-0100.",
             "note_ids": [f"f{a.id}", f"f{a.id}", "f999"]},
            {"topic": "Again", "summary": "Counted twice.", "note_ids": [f"f{a.id}"]},
            {"topic": "Nothing", "summary": "Rests on nothing.", "note_ids": ["f998"]},
        ],
        "left_out": [{"note_id": f"f{b.id}", "reason": "abusive"},
                     {"note_id": f"f{b.id}", "reason": "unclear"}],
    }  # fmt: skip
    themes, outcomes = mf.validate(data, [a, b, c])
    assert [(t.topic, t.notes) for t in themes] == [("Slow", 1)]
    assert "914" not in themes[0].summary
    assert outcomes == {a.id: "summarized", b.id: "abusive", c.id: "unclear"}


def test_a_preview_marks_nothing_reported(db, people, fake):
    _meeting(db)
    _note(db, people["owner"], SLOW)
    _note(db, people["owner2"], RUDE)
    fake(_themes)
    from app.usecases import weekly_review as uc
    from app.usecases.base import Actor

    out = uc.preview(db, Actor(people["admin"]), now=MONDAY)
    assert out.board_meeting == "Thursday, March 4 at 7 PM" and out.feedback_notes == 2
    assert all(r.reported_on is None for r in db.scalars(select(ManagementFeedback)))
