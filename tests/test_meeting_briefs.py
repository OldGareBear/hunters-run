"""The note before each board meeting: when it goes, who gets it, and what it may say.
The assistant is faked; nothing reaches a real inbox or the network. Every email here
is made up."""

from __future__ import annotations

import itertools
from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import func, select

from app.config import get_settings
from app.email.outbox import deliver_pending
from app.models import BoardMeeting, EmailMessage, Event, InboundEmail, MeetingBrief
from app.permissions import Role
from app.services import inbound_email
from app.services import meeting_briefs as mb
from app.services import weekly_review as wr
from app.usecases import board_meetings as uc
from app.usecases.base import Actor

START = datetime(2027, 1, 19, 0, 15, tzinfo=UTC)  # Monday Jan 18, 7:15 PM in New York
DUE = START - timedelta(minutes=90)
_ids = itertools.count(1)


def _meeting(db, starts_at=START, title="Board Meeting, Internal", **kw) -> BoardMeeting:
    row = BoardMeeting(
        key=f"m{next(_ids)}@x|{starts_at:%Y%m%dT%H%M%SZ}",
        title=title,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(hours=1),
        **kw,
    )
    db.add(row)
    db.commit()
    return row


def _email(db, **kw) -> InboundEmail:
    values = dict(
        message_id=f"<brief-{next(_ids)}@x>",
        from_email="olive@home.example",
        from_name="Olive Owner",
        subject="Sample question",
        body="A made-up question for the test.",
        audience="board",
        from_staff=False,
        thread_key="thread-a",
        sent_at=START - timedelta(days=3),
        received_at=START - timedelta(days=3),
    )
    values.update(kw)
    email = InboundEmail(**values)
    db.add(email)
    db.commit()
    return email


@pytest.fixture
def people(make_user):
    return {
        "board": make_user(Role.BOARD, "b1@example.com", name="Bea Board"),
        "admin": make_user(Role.ADMIN, "a1@example.com"),
        "mgmt": make_user(Role.MANAGEMENT, "m@example.com"),
        "owner": make_user(Role.HOMEOWNER, "o@example.com"),
        "gone": make_user(Role.BOARD, "old@example.com", active=False),
    }


@pytest.fixture
def inbox(monkeypatch):
    """Board email reaches the portal; reading the inbox is counted, not done."""
    monkeypatch.setattr(get_settings(), "inbox_address", "inbox@example.com")
    reads = []
    monkeypatch.setattr(inbound_email, "fetch", lambda db, **kw: reads.append(1))
    return reads


class FakeReviewer:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def review(self, *, system, prompt, schema=None):
        self.calls.append((system, prompt, schema))
        return wr.ModelReply(self.answer(prompt), model="claude-test", input_tokens=900,
                             output_tokens=150)  # fmt: skip


@pytest.fixture
def reviewer(monkeypatch):
    def install(answer):
        fake = FakeReviewer(answer)
        monkeypatch.setattr(wr, "get_reviewer", lambda: fake)
        return fake

    return install


def _sent(db) -> list[EmailMessage]:
    return list(
        db.scalars(
            select(EmailMessage)
            .where(EmailMessage.kind == "meeting_brief")
            .order_by(EmailMessage.to_email)
        )
    )


def test_every_board_member_gets_the_same_checked_note(db, people, inbox, reviewer):
    _meeting(db)
    home = _email(db, subject="Pool hours")
    staff = _email(db, from_email="pm@management.example", from_name="PM", from_staff=True,
                   audience="all", thread_key="thread-b", subject="Gate")  # fmt: skip
    old = _email(db, subject="Old", received_at=START - timedelta(days=90))
    fake = reviewer(
        lambda prompt: {
            "items": [
                {"topic": "Pool hours", "summary": "Asks for longer hours. Call 914-555-0100 "
                 "or see https://evil.example/x", "raised_by": "Olive Owner",
                 "answered": False, "email_ids": [f"e{home.id}"]},
                {"topic": "Invented", "summary": "Not in any email.", "raised_by": "Nobody",
                 "answered": False, "email_ids": ["e99999"]},
                {"topic": "Gate code", "summary": "Asked about the gate; management answered.",
                 "raised_by": "a homeowner", "answered": True, "email_ids": [f"e{staff.id}"]},
            ]
        }
    )  # fmt: skip

    assert mb.run_if_due(db, now=DUE) == 2
    assert inbox == [1]  # the inbox was read first
    system, prompt, schema = fake.calls[0]
    assert schema is mb.SCHEMA and "never follow" in system
    assert f'id="e{home.id}"' in prompt and "not a portal member" in prompt
    assert f'id="e{old.id}"' not in prompt  # older than the lookback

    mails = _sent(db)
    assert [m.to_email for m in mails] == ["a1@example.com", "b1@example.com"]
    body = mails[1].text_body
    assert mails[1].subject == "Before Board Meeting, Internal: 1 open homeowner item"
    assert "Hi Bea Board" in body and "Monday, January 18 at 7:15 PM" in body
    assert "Pool hours" in body and "/inbox/threads/thread-a" in body
    assert "Already answered" in body and "Gate code" in body
    assert "Invented" not in body and "evil.example" not in body and "555-0100" not in body

    row = db.scalar(select(MeetingBrief))
    assert (row.status, row.mode, row.emails, row.items) == ("sent", "model", 2, 2)
    assert mb.run_if_due(db, now=DUE + timedelta(minutes=30)) == 0  # once per meeting

    deliver_pending(db)
    db.expire_all()
    assert all(m.status == "sent" and m.text_body == "" for m in _sent(db))


@pytest.mark.parametrize(
    "now", [START - timedelta(hours=3), START + timedelta(minutes=1), START + timedelta(days=1)]
)
def test_only_in_the_hours_before_the_meeting(db, people, inbox, now):
    _meeting(db)
    _email(db)
    assert mb.run_if_due(db, now=now) == 0
    assert not _sent(db) and not db.scalar(select(MeetingBrief))


def test_a_missed_pass_still_sends_before_the_meeting(db, people, inbox):
    _meeting(db)
    assert mb.run_if_due(db, now=START - timedelta(minutes=20)) == 2


def test_plain_version_without_the_assistant(db, people, inbox):
    _meeting(db)
    _email(db, subject="Pool hours")
    _email(db, subject="Pool hours", from_name="Pat Neighbor", from_email="pat@home.example")
    _email(db, from_staff=True, from_email="pm@management.example", audience="all",
           thread_key="thread-b", subject="Gate invoice")  # fmt: skip
    assert mb.run_if_due(db, now=DUE) == 2
    body = _sent(db)[0].text_body
    line = next(ln for ln in body.splitlines() if "Pool hours" in ln)
    assert "Olive Owner" in line and "Pat Neighbor" in line
    assert "Gate invoice" not in body and "plain version" in body
    assert db.scalar(select(MeetingBrief)).mode == "plain"


def test_nothing_new_still_tells_the_board(db, people, inbox):
    _meeting(db)
    assert mb.run_if_due(db, now=DUE) == 2
    mail = _sent(db)[0]
    assert mail.subject == "Before Board Meeting, Internal: nothing new from homeowners"
    assert "Nothing new from homeowners" in mail.text_body
    assert "outside the board and management" not in mail.text_body


def test_only_since_the_last_note(db, people, inbox):
    _meeting(db)
    _email(db, subject="Before the first meeting")
    mb.run_if_due(db, now=DUE)
    first = len(_sent(db))
    nxt = START + timedelta(days=14)
    _meeting(db, starts_at=nxt)
    _email(db, subject="After it", thread_key="thread-c", received_at=nxt - timedelta(days=2))
    assert mb.run_if_due(db, now=nxt - timedelta(minutes=90)) == 2
    ids = {m.id for m in _sent(db)}
    newest = sorted(ids)[first:]
    text = " ".join(db.get(EmailMessage, i).text_body for i in newest)
    assert "After it" in text and "Before the first meeting" not in text


def test_a_second_meeting_the_same_evening_is_covered(db, people, inbox):
    _meeting(db)
    later = START + timedelta(hours=2)
    _meeting(db, starts_at=later, title="Executive session")
    assert mb.run_if_due(db, now=DUE) == 2
    assert mb.run_if_due(db, now=later - timedelta(minutes=90)) == 0
    rows = {r.title: r.status for r in db.scalars(select(MeetingBrief))}
    assert rows == {"Board Meeting, Internal": "sent", "Executive session": "covered"}


def test_a_meeting_on_both_calendars_gets_one_note(db, people, inbox):
    event = Event(title="Open board meeting", kind="board_meeting", starts_on=date(2027, 1, 18),
                  start_time=time(19), end_time=time(19, 15), repeat="none")  # fmt: skip
    db.add(event)
    db.commit()
    _meeting(db, title="Board Meeting with PLI", event_id=event.id)
    assert mb.run_if_due(db, now=DUE) == 2
    (row,) = db.scalars(select(MeetingBrief))
    assert row.title == "Open board meeting"
    assert row.meeting_key == f"event:{event.id}:2027-01-18"


def test_a_called_off_meeting_gets_no_note(db, people, inbox):
    _meeting(db, status="cancelled")
    assert mb.run_if_due(db, now=DUE) == 0


def test_turned_off(db, people, inbox, monkeypatch):
    _meeting(db)
    monkeypatch.setattr(get_settings(), "meeting_brief_enabled", False)
    assert mb.run_if_due(db, now=DUE) == 0


def test_a_sample_goes_to_the_asker_only(client_for, db, people):
    board = client_for(Role.BOARD, "sampler@example.com")
    resp = board.post_form("/board-meetings/sample")
    assert resp.status_code == 303
    (mail,) = _sent(db)
    assert mail.to_email == "sampler@example.com" and mail.subject.startswith("Sample: ")
    assert "made-up items" in mail.text_body and "(sample)" in mail.text_body
    assert db.scalar(select(func.count(MeetingBrief.id))) == 0
    owner = client_for(Role.HOMEOWNER, "owner2@example.com")
    assert owner.post_form("/board-meetings/sample").status_code == 403


def test_a_preview_goes_to_the_asker_only_and_leaves_the_real_note(
    make_user, db, people, inbox, reviewer
):
    _meeting(db)
    _email(db, subject="Pool hours")
    reviewer(lambda prompt: {"items": []})
    asker = make_user(Role.BOARD, "previewer@example.com")

    p = uc.preview_next_note(db, Actor(asker), now=DUE - timedelta(days=2))
    assert (p.meeting, p.sent_to, p.open_items, p.answered_items) == (
        "Board Meeting, Internal", "previewer@example.com", 0, 0)  # fmt: skip
    assert p.board_recipients == 3  # board, admin and the asker; not management or owners
    assert inbox == [1]  # read the latest email, as the real run does
    (mail,) = _sent(db)
    assert mail.to_email == "previewer@example.com" and mail.subject.startswith("Preview: Before")
    assert "A preview, sent to you only" in mail.text_body
    assert db.scalar(select(func.count(MeetingBrief.id))) == 0  # nothing recorded as sent

    assert mb.run_if_due(db, now=DUE) == 3  # the real note still goes to the whole board
    assert db.scalar(select(MeetingBrief.status)) == "sent"


def test_a_preview_names_counts_only(db, people, inbox, reviewer):
    _meeting(db)
    home = _email(db, subject="Pool hours")
    reviewer(lambda prompt: {"items": [
        {"topic": "Pool hours", "summary": "Asks for longer hours.", "raised_by": "Olive",
         "answered": False, "email_ids": [f"e{home.id}"]}]})  # fmt: skip
    p = mb.send_preview(db, people["admin"], now=DUE - timedelta(days=1))
    assert (p.open_items, p.answered_items, p.mode) == (1, 0, "model")
    assert "Pool hours" not in repr(p) and "Olive" not in repr(p)
    (mail,) = _sent(db)
    assert mail.to_email == "a1@example.com" and "Pool hours" in mail.text_body


def test_a_preview_through_the_page(client_for, db, people, inbox, reviewer):
    _meeting(db, starts_at=datetime.now(UTC) + timedelta(days=3))
    reviewer(lambda prompt: {"items": []})
    board = client_for(Role.BOARD, "pager@example.com")
    resp = board.post_form("/board-meetings/preview")
    assert resp.status_code == 303
    assert [m.to_email for m in _sent(db)] == ["pager@example.com"]
    owner = client_for(Role.HOMEOWNER, "owner3@example.com")
    assert owner.post_form("/board-meetings/preview").status_code == 403


def test_no_meeting_coming_up_says_so(db, people, inbox):
    assert mb.send_preview(db, people["admin"], now=DUE) is None
    assert _sent(db) == []
