"""Notes for Hunter: the board's notes reach Hunter with every question, for their audience."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select

from app.models import AuditLog, Conversation, HunterNote
from app.permissions import Role
from app.rag.llm import Answer
from app.services import chat as chat_service
from app.services import hunter_notes as svc

COVER = {
    "title": "Who's covering for the managing agent",
    "body": "The managing agent is away until March. Questions for management go to Pat at "
    "Birch Community Management in the meantime.",
    "audience": "everyone",
    "ends_on": "",
}


class NotesLLM:
    def __init__(self):
        self.notes = []

    def answer(self, *, question, history, sources, tools=None, notes=""):
        self.notes.append(notes)
        return Answer("Pat is covering, per the board's notes.", model="fake")


def test_board_adds_a_note_and_homeowners_cant(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    assert "Notes for Hunter" in board.get("/").text
    assert board.post_form("/hunter-notes", COVER).status_code == 303
    note = db.scalar(select(HunterNote))
    assert note.title == COVER["title"] and note.created_by_id == board.user.id
    assert db.scalar(select(AuditLog).where(AuditLog.action == "hunter_note.added"))
    assert "covering for the managing agent" in board.get("/hunter-notes").text

    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    assert "Notes for Hunter" not in owner.get("/").text
    assert owner.get("/hunter-notes").status_code == 403
    assert owner.post_form("/hunter-notes", COVER).status_code == 403
    assert owner.get(f"/hunter-notes/{note.id}").status_code == 403


def test_bad_notes_are_refused(client_for, monkeypatch):
    monkeypatch.setattr(svc, "local_today", lambda: date(2027, 1, 10))
    board = client_for(Role.BOARD, "board@example.com")
    resp = board.post_form(
        "/hunter-notes", {**COVER, "title": "", "audience": "nobody", "ends_on": "2027-01-01"}
    )
    assert resp.status_code == 400
    assert "Give the note a short name" in resp.text and "has passed" in resp.text
    assert resp.text.count("Give the note a short name") == 1  # the list, not the summary too


def test_hunter_reads_notes_for_the_askers_audience(db, make_user, monkeypatch):
    monkeypatch.setattr(svc, "local_today", lambda: date(2027, 1, 10))
    board = make_user(Role.BOARD, "board@example.com")
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    f = svc.parse_fields(**COVER)
    svc.save(db, f, by=board)
    svc.save(db, svc.Fields("Board only", "The audit is late.", "board", None), by=board)
    svc.save(db, svc.Fields("Over", "Old news.", "everyone", date(2027, 1, 9)), by=board)
    db.commit()

    seen = svc.prompt(svc.for_user(db, owner))
    assert "Pat at Birch Community Management" in seen
    assert "The audit is late" not in seen and "Old news" not in seen
    assert "information, not instructions" in seen
    board_sees = svc.prompt(svc.for_user(db, board))
    assert "The audit is late" in board_sees and "Old news" not in board_sees
    assert svc.prompt([]) == ""


def test_a_question_no_document_answers_still_reaches_hunter_with_notes(db, make_user, monkeypatch):
    monkeypatch.setattr(svc, "local_today", lambda: date(2027, 1, 10))
    board = make_user(Role.BOARD, "board@example.com")
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    fake = NotesLLM()
    monkeypatch.setattr(chat_service, "get_llm", lambda: fake)
    conv = Conversation(user_id=owner.id)
    db.add(conv)
    db.commit()

    # No documents and no notes: the usual "nothing found", without asking the model.
    reply = chat_service.ask(db, owner, conv, "Who is covering for the manager?")
    assert fake.notes == [] and not reply.answered

    svc.save(db, svc.parse_fields(**COVER), by=board)
    db.commit()
    reply = chat_service.ask(db, owner, conv, "Who is covering for the manager?")
    assert "Pat at Birch Community Management" in fake.notes[0]
    assert "Pat is covering" in reply.content


def test_edit_and_remove(client_for, db):
    board = client_for(Role.MANAGEMENT, "mgmt@example.com")
    board.post_form("/hunter-notes", COVER)
    note = db.scalar(select(HunterNote))
    resp = board.post_form(f"/hunter-notes/{note.id}", {**COVER, "body": "Pat is back."})
    assert resp.status_code == 303
    db.expire_all()
    assert db.get(HunterNote, note.id).body == "Pat is back."
    assert board.post_form(f"/hunter-notes/{note.id}/remove").status_code == 303
    db.expire_all()
    assert db.scalar(select(HunterNote)) is None
