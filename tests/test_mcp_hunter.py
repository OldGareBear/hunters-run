"""Hunter through the MCP: asking it, and reading what it knows beyond the documents. Each
answers exactly as the website would for the person signed in, and no further."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import utcnow
from app.models import ChatMessage, Conversation, Duty, DutyInstance
from app.permissions import Role
from app.rag.llm import Answer, Citation
from app.services import chat as chat_service
from app.services import documents as doc_service
from app.services import email_index as ei
from app.services import hunter_notes
from app.services.events import local_today
from app.usecases import access_tokens
from app.usecases.base import Actor
from tests.test_email_index import ROOT, _mail, _pdf, _read, _thread_doc
from tests.test_inbound_email import INBOX

SECRET = "Executive session. The landscaping contract is capped at 84000 dollars."
POOL = "Pool rules. The pool is open from 10 AM to 8 PM daily."


class RecordingLLM:
    def __init__(self):
        self.calls = []

    def answer(self, *, question, history, sources, tools=None, notes=""):
        self.calls.append(
            {"question": question, "history": history, "sources": sources,
             "tools": tools, "notes": notes}
        )  # fmt: skip
        return Answer("It's open 10 to 8.[[src:0]]", [Citation(0, sources[0].text[:30])], "fake")


@pytest.fixture
def llm(monkeypatch):
    fake = RecordingLLM()
    monkeypatch.setattr(chat_service, "get_llm", lambda: fake)
    monkeypatch.setattr(get_settings(), "retrieval", "keyword")
    return fake


@pytest.fixture
def library(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    for title, text, roles in [
        ("Executive minutes", SECRET, ["board"]),
        ("Pool rules", POOL, ["board", "management", "homeowner"]),
    ]:
        doc_service.create_document(
            db, uploader=admin, title=title, description="", filename=f"{title}.txt",
            data=text.encode(), declared_type="text/plain", roles=roles,
        )  # fmt: skip
    db.commit()


@pytest.fixture
def token_for(db, make_user):
    def _for(role: Role, email: str | None = None) -> str:
        user = make_user(role, email)
        return access_tokens.create(db, Actor(user), name="Claude", days=30).secret

    return _for


@pytest.fixture
def call(client):
    counter = iter(range(1, 1000))

    def _call(token: str, method: str, params: dict | None = None):
        message = {"jsonrpc": "2.0", "id": next(counter), "method": method}
        if params is not None:
            message["params"] = params
        return client.post("/mcp", json=message, headers={"Authorization": f"Bearer {token}"})

    return _call


def _result(call, token, name, **arguments):
    resp = call(token, "tools/call", {"name": name, "arguments": arguments})
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


def _not_offered(call, token, name) -> bool:
    """A tool the person's role doesn't allow isn't listed, and calling it is refused."""
    resp = call(token, "tools/call", {"name": name, "arguments": {}}).json()
    return name not in _names(call, token) and resp["error"]["code"] == -32602


def _names(call, token):
    return {t["name"] for t in call(token, "tools/list").json()["result"]["tools"]}


# --- ask_hunter ----------------------------------------------------------------------


def test_hunter_answers_from_what_the_person_may_read(call, token_for, library, llm, db):
    owner = token_for(Role.HOMEOWNER, "owner@example.com")
    result = _result(
        call, owner, "ask_hunter", question="When is the pool open, and the landscaping cap?"
    )
    assert not result.get("isError"), result
    answer = result["structuredContent"]
    assert answer["answer"] == "It's open 10 to 8.[1]" and answer["answered"] is True
    assert [c["title"] for c in answer["citations"]] == ["Pool rules"]
    # The board's minutes never reached the model, and no website-only buttons were offered.
    sent = llm.calls[-1]
    assert all("84000" not in s.text for s in sent["sources"])
    assert sent["tools"] is None

    # It's kept in the person's own Hunter conversations, and a follow-up continues it.
    conv = db.get(Conversation, answer["conversation_id"])
    assert conv.user.email == "owner@example.com"
    again = _result(call, owner, "ask_hunter", question="And on Sundays?",
                    conversation_id=answer["conversation_id"])["structuredContent"]  # fmt: skip
    assert again["conversation_id"] == answer["conversation_id"]
    assert llm.calls[-1]["history"][0]["content"].startswith("When is the pool open")
    turns = db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conv.id)).all()
    assert len(turns) == 4


def test_someone_elses_conversation_isnt_found(call, token_for, library, llm):
    owner = token_for(Role.HOMEOWNER, "owner@example.com")
    other = token_for(Role.HOMEOWNER, "other@example.com")
    first = _result(call, owner, "ask_hunter", question="When is the pool open?")
    conv = first["structuredContent"]["conversation_id"]
    result = _result(call, other, "ask_hunter", question="What did they ask?", conversation_id=conv)
    assert result["isError"] and result["structuredContent"]["error"]["code"] == "not_found"


def test_the_chat_pages_daily_limit_holds(call, token_for, library, llm, monkeypatch):
    monkeypatch.setattr(get_settings(), "chat_daily_limit_per_user", 1)
    owner = token_for(Role.HOMEOWNER, "owner@example.com")
    assert not _result(call, owner, "ask_hunter", question="When is the pool open?").get("isError")
    result = _result(call, owner, "ask_hunter", question="When does the pool close?")
    assert result["isError"] and result["structuredContent"]["error"]["code"] == "limit_reached"
    assert len(llm.calls) == 1


def test_an_empty_question_is_refused(call, token_for, llm):
    result = _result(call, token_for(Role.HOMEOWNER), "ask_hunter", question="   ")
    assert result["isError"] and result["structuredContent"]["error"]["code"] == "invalid"
    assert llm.calls == []


# --- the board's notes and what was marked done ------------------------------------------


def test_notes_follow_their_audience(call, token_for, db, make_user, monkeypatch):
    monkeypatch.setattr(hunter_notes, "local_today", lambda: date(2027, 1, 10))
    writer = make_user(Role.BOARD, "writer@example.com")
    for title, body, audience, ends in [
        ("Who's filling in", "Pat covers for the managing agent.", "everyone", None),
        ("Board only", "The audit is late.", "board", None),
        ("Over", "Old news.", "everyone", date(2027, 1, 9)),
    ]:
        hunter_notes.save(db, hunter_notes.Fields(title, body, audience, ends), by=writer)
    db.commit()

    owner = _result(call, token_for(Role.HOMEOWNER), "hunter_notes")["structuredContent"]
    assert [n["title"] for n in owner["notes"]] == ["Who's filling in"]
    board = _result(call, token_for(Role.BOARD), "hunter_notes")["structuredContent"]
    assert {n["title"] for n in board["notes"]} == {"Who's filling in", "Board only"}
    assert next(n for n in board["notes"] if n["title"] == "Board only")["for_board_only"]


def test_finished_duties_are_for_the_board_and_management(call, token_for, db):
    duty = Duty(title="Winterize the pool", owners=["board"], first_due=date(2026, 11, 1),
                repeat="yearly", tracked_from=date(2026, 1, 1))  # fmt: skip
    db.add(duty)
    db.flush()
    db.add(DutyInstance(duty_id=duty.id, due=date(2026, 11, 1), completed_at=utcnow(),
                        note="Done by Blue Wave."))  # fmt: skip
    db.commit()

    owner = token_for(Role.HOMEOWNER)
    assert _not_offered(call, owner, "recently_finished_duties")

    for role in (Role.BOARD, Role.MANAGEMENT):
        token = token_for(role)
        assert "recently_finished_duties" in _names(call, token)
        done = _result(call, token, "recently_finished_duties", days=30)["structuredContent"]
        assert [(d["title"], d["due"], d["note"]) for d in done["finished"]] == [
            ("Winterize the pool", "2026-11-01", "Done by Blue Wave.")
        ]
    bad = _result(call, token_for(Role.BOARD, "b2@example.com"), "recently_finished_duties", days=0)
    assert bad["isError"]


# --- board email threads --------------------------------------------------------------


@pytest.fixture
def thread(db, make_user, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "inbox_address", INBOX)
    monkeypatch.setattr(s, "inbox_app_password", "app-password")
    make_user(Role.BOARD, "pat@board.example", name="Pat")
    make_user(Role.MANAGEMENT, "mgr@mgmt.example", name="Morgan")
    _read(db, _mail(files=[("quote.pdf", "application", "pdf", _pdf("Quote total 18,400."))]))
    _read(db, _mail(subject="Re: Pool resurfacing", body="Agreed.\n\n> We picked Blue Wave",
                    message_id="<r2@x>", replying_to=ROOT,
                    date="Sat, 27 Feb 2027 09:00:00 -0500"))  # fmt: skip
    db.commit()
    return _thread_doc(db)


def test_the_board_reads_a_whole_thread(call, token_for, thread, db):
    board = token_for(Role.BOARD)
    read = _result(call, board, "get_email_thread", document_id=thread.id)["structuredContent"]
    assert read["thread_document_id"] == thread.id
    assert [m["text"] for m in read["messages"]] == [
        "We picked Blue Wave Pools to resurface the pool for 18,400 dollars in April.",
        "Agreed.",
    ]
    first = read["messages"][0]
    assert first["from_email"] == "pat@board.example" and first["attachments"] == ["quote.pdf"]
    assert [a["title"] for a in read["attachments"]] and read["title"].startswith("Email:")

    # An attachment's id opens the same thread.
    att = next(d for d in ei.thread_documents(db, thread.source_rev) if d.id != thread.id)
    by_att = _result(call, board, "get_email_thread", document_id=att.id)["structuredContent"]
    assert by_att["thread_document_id"] == thread.id


def test_owners_and_management_cant_read_the_boards_email(call, token_for, thread, library):
    for role in (Role.HOMEOWNER, Role.MANAGEMENT):
        result = _result(call, token_for(role), "get_email_thread", document_id=thread.id)
        assert result["isError"] and result["structuredContent"]["error"]["code"] == "not_found"
        assert "Blue Wave" not in result["content"][0]["text"]


def test_a_document_that_isnt_email_isnt_a_thread(call, token_for, library, db):
    from app.models import Document

    pool = db.scalar(select(Document).where(Document.title == "Pool rules"))
    result = _result(call, token_for(Role.HOMEOWNER), "get_email_thread", document_id=pool.id)
    assert result["isError"] and result["structuredContent"]["error"]["code"] == "not_found"


# --- the duty calendar and the community calendar, past and future ----------------------


def test_the_duty_calendar_shows_done_open_and_overdue(call, token_for, db, make_user):
    today = local_today()
    marker = make_user(Role.BOARD, "pat@example.com", name="Pat")
    duty = Duty(title="Check the gate", owners=["board"], first_due=today.replace(day=1),
                repeat="weekly", tracked_from=today.replace(day=1))  # fmt: skip
    db.add(duty)
    db.flush()
    db.add(DutyInstance(duty_id=duty.id, due=duty.first_due, completed_by_id=marker.id,
                        note="Latch oiled."))  # fmt: skip
    db.commit()

    owner = token_for(Role.HOMEOWNER)
    assert _not_offered(call, owner, "duty_calendar")

    board = token_for(Role.BOARD)
    span = {"start": duty.first_due.isoformat(), "end": (today + timedelta(days=14)).isoformat()}
    rows = _result(call, board, "duty_calendar", **span)["structuredContent"]["duties"]
    first = rows[0]
    assert (first["due"], first["status"], first["done_by"], first["note"]) == (
        duty.first_due.isoformat(),
        "done",
        "Pat",
        "Latch oiled.",
    )
    for row in rows[1:]:
        due = date.fromisoformat(row["due"])
        assert row["status"] == ("overdue" if due < today else "open") and row["done_by"] == ""
    assert len(rows) >= 3

    too_long = {"start": "2026-01-01", "end": "2027-06-01"}
    assert _result(call, board, "duty_calendar", **too_long)["isError"]
    backwards = {"start": "2026-02-01", "end": "2026-01-01"}
    assert _result(call, board, "duty_calendar", **backwards)["isError"]


def test_everyone_reads_the_calendar_past_and_future(call, token_for, db):
    from datetime import time

    from app.models import Event

    today = local_today()
    db.add(Event(title="Board meeting", kind="meeting", starts_on=today - timedelta(days=20),
                 start_time=time(19, 0), repeat="none"))  # fmt: skip
    db.add(Event(title="Holiday party", kind="social", starts_on=today + timedelta(days=10),
                 start_time=time(18, 0), repeat="none"))  # fmt: skip
    db.commit()

    owner = token_for(Role.HOMEOWNER)
    events = _result(call, owner, "community_calendar")["structuredContent"]["events"]
    assert [e["title"] for e in events] == ["Board meeting", "Holiday party"]
    later = {"start": today.isoformat(), "end": (today + timedelta(days=30)).isoformat()}
    events = _result(call, owner, "community_calendar", **later)["structuredContent"]["events"]
    assert [e["title"] for e in events] == ["Holiday party"]
