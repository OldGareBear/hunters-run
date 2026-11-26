"""A new HOA's setup, on the Setup page or with Hunter (app/services/setup.py)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config import base_settings
from app.db import utcnow
from app.models import ChatMessage, Conversation, SetupAnswer, SignupRequest
from app.permissions import Role
from app.rag.llm import Answer
from app.services import chat as chat_service
from app.services import setup as svc
from app.services.booking_tools import BookingTools
from app.tenancy import for_community


@pytest.fixture
def signed_up(db):
    """The test community started on the sign-up page."""
    db.add(
        SignupRequest(
            email="pat@example.com",
            full_name="Pat Doe",
            hoa_name="Birch Grove HOA",
            slug="birch",
            wants="",
            ip="",
            token_hash="x" * 64,
            expires_at=utcnow() + timedelta(hours=1),
            confirmed_at=utcnow(),
            community_id=1,
        )
    )
    db.commit()


@pytest.fixture
def notify(monkeypatch):
    monkeypatch.setenv("SIGNUP_NOTIFY_EMAILS", "owner@acme.example")
    base_settings.cache_clear()
    yield
    base_settings.cache_clear()


class FakeLLM:
    def __init__(self):
        self.tools = "unset"

    def answer(self, *, question, history, sources, tools=None, notes=""):
        self.tools = tools
        if tools is not None and any(d["name"] == "save_setup_answer" for d in tools.definitions):
            tools.run("save_setup_answer", {"step": "documents", "answer": "In a Dropbox folder"})
        return Answer("Saved. Next: does your HOA have its own email address?", model="fake")


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(chat_service, "get_llm", lambda: fake)
    return fake


def test_an_administrator_answers_on_the_setup_page(client_for, db):
    c = client_for(Role.ADMIN)
    page = c.get("/setup")
    assert page.status_code == 200
    for step in svc.STEPS:
        assert step.question.replace("'", "&#39;") in page.text
    assert "Want us to do this for you?" not in page.text  # no one to ask here
    resp = c.post_form("/setup/documents", {"answer": "  A filing cabinet and Dropbox "})
    assert resp.status_code == 303
    row = db.scalar(select(SetupAnswer).where(SetupAnswer.key == "documents"))
    assert row.answer == "A filing cabinet and Dropbox" and row.updated_by_id == c.user.id
    assert "A filing cabinet and Dropbox" in c.get("/setup").text
    assert c.post_form("/setup/nonsense", {"answer": "x"}).status_code == 404


def test_only_administrators_set_up(client_for):
    for role in (Role.BOARD, Role.MANAGEMENT, Role.HOMEOWNER):
        c = client_for(role)
        assert c.get("/setup", follow_redirects=False).status_code == 403
        assert c.post_form("/setup/documents", {"answer": "x"}).status_code == 403


def test_a_signed_up_hoa_is_nudged_until_setup_is_finished(client_for, db, signed_up):
    admin = client_for(Role.ADMIN)
    assert "Answer a few setup questions" in admin.get("/chat").text
    assert "Answer a few setup questions" not in client_for(Role.BOARD).get("/chat").text
    assert admin.post_form("/setup/finish", {"done": "1"}).status_code == 303
    assert svc.is_finished(db)
    assert "Answer a few setup questions" not in admin.get("/chat").text
    assert "Open setup again" in admin.get("/setup").text
    admin.post_form("/setup/finish", {"done": "0"})
    db.expire_all()
    assert not svc.is_finished(db)


def test_an_hoa_that_didnt_sign_up_isnt_nudged(client_for):
    assert "Answer a few setup questions" not in client_for(Role.ADMIN).get("/chat").text


def test_asking_for_help_emails_us_and_replies_to_the_administrator(client_for, db, notify, outbox):
    c = client_for(Role.ADMIN, "pat@example.com")
    c.post_form("/setup/documents", {"answer": "Boxes of paper minutes"})
    assert "Want us to do this for you?" in c.get("/setup").text
    resp = c.post_form("/setup/documents/help")
    assert resp.status_code == 303
    msg = outbox[-1]
    assert msg.to == "owner@acme.example" and msg.reply_to == "pat@example.com"
    assert msg.subject == "Setup help: Your documents"
    assert "Boxes of paper minutes" in msg.text and "pat@example.com" in msg.text
    row = db.scalar(select(SetupAnswer).where(SetupAnswer.key == "documents"))
    assert row.help_requested_at is not None
    assert "You asked us for help with this" in c.get("/setup").text

    c.post_form("/setup/all/help", {"note": "We'd rather you did it all"})
    everything = outbox[-1]
    assert everything.subject == "Setup help: everything"
    for step in svc.STEPS:
        assert step.title in everything.text
    assert "We'd rather you did it all" in everything.text
    assert c.post_form("/setup/nonsense/help").status_code == 404


def test_without_anyone_to_ask_no_help_is_sent(client_for, outbox):
    resp = client_for(Role.ADMIN).post_form("/setup/documents/help")
    assert resp.status_code == 303 and not outbox


def test_hunters_setup_tools(db, make_user, notify):
    admin = make_user(Role.ADMIN, "a@example.com")
    t = svc.SetupTools.for_user(db, admin)
    assert "- documents: Where does your HOA keep" in t.prompt()
    assert t.run("save_setup_answer", {"step": "email", "answer": "board@birch.example"}) == (
        "Saved.",
        False,
    )
    assert db.scalar(select(SetupAnswer.answer).where(SetupAnswer.key == "email")) == (
        "board@birch.example"
    )
    assert "Answer so far: board@birch.example" in t.prompt()
    text, err = t.run("offer_setup_help", {"step": "documents"})
    assert not err and "Nothing is sent unless they press it" in text
    assert t.run("offer_setup_help", {"step": "documents"})[1]  # once per step
    assert t.proposals == [
        {"kind": "setup_saved", "step": "email", "title": "Your HOA's email"},
        {"kind": "setup_help", "step": "documents", "title": "Your documents"},
    ]
    for name, args in [
        ("save_setup_answer", {"step": "moon", "answer": "x"}),
        ("save_setup_answer", {"step": "email", "answer": "  "}),
        ("offer_setup_help", {"step": "moon"}),
        ("invite_board", {}),
    ]:
        assert t.run(name, args)[1], name
    assert svc.SetupTools.for_user(db, make_user(Role.BOARD, "b@example.com")) is None
    svc.finish(db, admin)
    assert svc.SetupTools.for_user(db, admin) is None


def test_help_isnt_offered_without_anyone_to_ask(db, make_user):
    t = svc.SetupTools(db, make_user(Role.ADMIN, "a@example.com"))
    text, err = t.run("offer_setup_help", {"step": "all"})
    assert err and "isn't offered" in text and not t.proposals


def test_hunter_sets_up_only_in_a_conversation_about_setup(db, make_user, llm):
    admin = make_user(Role.ADMIN, "a@example.com")
    conv = Conversation(user_id=admin.id)
    db.add(conv)
    db.flush()
    reply = chat_service.ask(db, admin, conv, "Help me set up our HOA's portal.")
    assert isinstance(llm.tools, svc.SetupTools)  # no documents yet, and still answered
    assert reply.answered and reply.actions[0]["kind"] == "setup_saved"
    assert db.scalar(select(SetupAnswer.answer).where(SetupAnswer.key == "documents")) == (
        "In a Dropbox folder"
    )
    db.refresh(conv)
    chat_service.ask(db, admin, conv, "We don't have one yet")  # a follow-up keeps them
    assert isinstance(llm.tools, svc.SetupTools)

    other = Conversation(user_id=admin.id)
    db.add(other)
    db.flush()
    llm.tools = "unset"
    chat_service.ask(db, admin, other, "Can I keep chickens?")
    assert llm.tools == "unset"  # nothing to answer from, and not about setup: no model call


def test_booking_and_setup_tools_together(db, make_user, notify):
    admin = make_user(Role.ADMIN, "a@example.com")
    both = svc.combine(BookingTools(db, admin), svc.SetupTools(db, admin))
    names = [d["name"] for d in both.definitions]
    assert names == ["check_open_times", "propose_booking", "save_setup_answer", "offer_setup_help"]
    assert "Bookable spaces" in both.prompt() and "Setting up the portal" in both.prompt()
    both.run("offer_setup_help", {"step": "all"})
    assert both.proposals == [{"kind": "setup_help", "step": "all", "title": "everything"}]
    assert both.run("nothing", {}) == ("There's no tool called nothing.", True)
    assert svc.combine(None, None) is None


def test_hunters_buttons_show_under_its_answer(client_for, db, notify):
    c = client_for(Role.ADMIN)
    with for_community(1):
        conv = Conversation(user_id=c.user.id, title="Setup")
        db.add(conv)
        db.flush()
        db.add(
            ChatMessage(
                conversation_id=conv.id,
                role="assistant",
                content="Saved.",
                answered=True,
                actions=[
                    {"kind": "setup_saved", "step": "board", "title": "Your board"},
                    {"kind": "setup_help", "step": "documents", "title": "Your documents"},
                ],
            )
        )
        db.commit()
    page = c.get(f"/chat/{conv.id}").text
    assert "Saved to setup: Your board" in page and 'href="/setup#board"' in page
    assert 'action="/setup/documents/help"' in page and "Want us to do your documents" in page
