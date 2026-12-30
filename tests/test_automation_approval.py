"""The approval step, set by an automation's own words: the first few wait (the default),
every one waits, or none does; only the board may take it away; a single send can be
turned down."""

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import Automation, EmailMessage, User
from app.permissions import Role
from app.services import automation_approval as approval
from app.services import automations as auto
from app.services import weekly_review as wr
from tests.test_automations import WROTE, Fake, _forwards, _notice, _read, _runs
from tests.test_inbound_email import INBOX

NO_ASK = WROTE + " Send it without asking."
ALWAYS = WROTE + " Always ask a board member first."
FIVE = WROTE + " Ask for the first 5."


@pytest.fixture
def fake(monkeypatch):
    def install(**kw):
        f = Fake(**kw)
        monkeypatch.setattr(wr, "get_reviewer", lambda: f)
        return f

    return install


@pytest.fixture(autouse=True)
def setup(monkeypatch, make_user):
    s = get_settings()
    monkeypatch.setattr(s, "inbox_address", INBOX)
    monkeypatch.setattr(s, "inbox_app_password", "app-password")
    monkeypatch.setattr(s, "hoa_name", "Hunter's Run")
    make_user(Role.BOARD, "bea@example.com", name="Bea Board")
    make_user(Role.MANAGEMENT, "manager@example.com")


def _card(mode, words, count=0):
    return {**Fake().card, "approval": {"mode": mode, "count": count, "words": words}}


def _write(db, fake, wrote, card) -> Automation:
    fake(card=card)
    row = auto.save_draft(db, None, wrote, auto.compile_card(db, wrote))
    auto.set_status(row, auto.ON)
    db.commit()
    return row


def _asks(db):
    return db.scalars(select(EmailMessage).where(EmailMessage.kind == "automation_approval")).all()


def _bea(db):
    return db.scalar(select(User).where(User.email == "bea@example.com"))


# --- Reading it from the words ---------------------------------------------------------


def test_the_default_when_the_words_say_nothing():
    assert approval.read({"mode": "unsaid", "count": 0, "words": ""}, WROTE) == approval.Approval(
        approval.FIRST, get_settings().automations_first_approvals
    )
    assert approval.read(None, WROTE) == approval.default()


def test_the_words_set_it():
    assert approval.read({"mode": "none", "words": "Send it without asking"}, NO_ASK).mode == (
        approval.NEVER
    )
    assert approval.read(
        {"mode": "always", "words": "always ask a board member first"}, ALWAYS
    ) == (approval.Approval(approval.ALWAYS))
    assert approval.read(
        {"mode": "first", "count": 5, "words": "Ask for the first 5"}, FIVE
    ) == approval.Approval(approval.FIRST, 5)
    assert approval.read({"mode": "first", "count": 99, "words": "first 5"}, FIVE).count == 20


def test_words_they_did_not_write_count_for_nothing():
    read = approval.read({"mode": "none", "words": "send without asking"}, WROTE)
    assert read == approval.default()


# --- Running by it ----------------------------------------------------------------------


def test_send_without_asking_goes_straight_to_management(db, fake):
    a = _write(db, fake, NO_ASK, _card("none", "Send it without asking"))
    assert a.approval == approval.NEVER and a.approvals_left == 0
    _read(db, _notice(1))
    assert auto.run_pending(db).forwarded == 1
    (fwd,) = _forwards(db)
    assert fwd.subject.startswith("Hunter's Run: ")  # the community's prefix still applies
    assert not _asks(db)


def test_always_ask_waits_every_time(db, fake):
    a = _write(db, fake, ALWAYS, _card("always", "Always ask a board member first"))
    _read(db, _notice(1))
    assert auto.run_pending(db).waiting_approval == 1
    auto.approve(db, _runs(db)[0], _bea(db))
    db.refresh(a)
    assert a.approval == approval.ALWAYS
    assert "Every forward it sends waits" in _asks(db)[0].text_body
    assert approval.needs_yes(a)  # never counts down to sending on its own


def test_the_first_five_wait(db, fake):
    a = _write(db, fake, FIVE, _card("first", "Ask for the first 5", 5))
    assert a.approvals_left == 5
    assert approval.describe(a) == (
        "The next 5 forwards wait for a board member's yes, then it sends on its own."
    )


def test_a_single_forward_can_be_turned_down(db, fake):
    _write(db, fake, WROTE, Fake().card)
    _read(db, _notice(1))
    auto.run_pending(db)
    run = _runs(db)[0]
    auto.decline(db, run, _bea(db))
    assert run.status == auto.DECLINED and not _forwards(db)


def test_rewording_keeps_what_the_board_already_approved(db, fake):
    a = _write(db, fake, WROTE, Fake().card)
    a.approvals_left = 1  # one approved already
    db.commit()
    card = auto.compile_card(db, WROTE + " Only weekday notices.")
    auto.update_from_words(db, a, WROTE + " Only weekday notices.", card)
    assert a.approvals_left == 1  # same setting: not asked again
    fake(card=_card("always", "Always ask a board member first"))
    auto.update_from_words(db, a, ALWAYS, auto.compile_card(db, ALWAYS))
    assert a.approval == approval.ALWAYS


# --- Who may change it, and the page -----------------------------------------------------


def test_only_the_board_takes_the_step_away(db, fake, client_for):
    fake(card=_card("none", "Send it without asking"))
    m = client_for(Role.MANAGEMENT, "m3@example.com")
    resp = m.post_form("/automations", {"wrote": NO_ASK})
    assert resp.status_code == 400 and "Only a board member" in resp.text
    assert db.scalar(select(Automation).where(Automation.builtin == "")) is None
    fake(card=_card("always", "Always ask a board member first"))
    assert m.post_form("/automations", {"wrote": ALWAYS}).status_code == 303  # asking more is fine
    fake(card=_card("none", "Send it without asking"))
    b = client_for(Role.BOARD, "b4@example.com")
    assert b.post_form("/automations", {"wrote": NO_ASK}).status_code == 303


def test_the_card_shows_the_step_and_how_to_change_it(db, fake, client_for):
    fake()
    c = client_for(Role.BOARD, "b5@example.com")
    url = c.post_form("/automations", {"wrote": WROTE}).headers["location"]
    page = c.get(url).text
    assert "The next 2 forwards wait for a board member" in page
    assert "send without asking" in page and "turn down any one that waits" in page
    assert "send without asking" in c.get("/automations").text


def test_an_automation_s_words_and_status_change_over_mcp_with_the_page_s_checks(
    db, fake, client, make_user
):
    from tests.test_duty_tools import _mcp, _token

    a = _write(db, fake, WROTE, Fake().card)
    bea = _bea(db)

    def call(user, name, **args):
        reply = _mcp(client, _token(db, user, "read write"), "tools/call",
                     {"name": name, "arguments": args})  # fmt: skip
        return reply["result"]

    fake(card=_card("always", "Always ask a board member first"))
    done = call(bea, "change_automation", automation_id=a.id, wrote=ALWAYS)
    assert not done.get("isError"), done
    db.refresh(a)
    assert a.wrote == ALWAYS and a.approval == approval.ALWAYS
    assert a.status == auto.DRAFT  # its new card is checked before it runs again
    # Management can't take the board's check away here either.
    fake(card=_card("none", "Send it without asking"))
    manager = db.scalar(select(User).where(User.email == "manager@example.com"))
    refused = call(manager, "change_automation", automation_id=a.id, wrote=NO_ASK)
    assert refused.get("isError") and "Only a board member" in str(refused)
    db.refresh(a)
    assert a.wrote == ALWAYS
    on = call(bea, "set_automation_status", automation_id=a.id, status="on")
    assert not on.get("isError"), on
    db.refresh(a)
    assert a.status == auto.ON
