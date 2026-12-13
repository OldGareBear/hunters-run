"""Use cases for the board's email once it's a document: whether a thread (and its
attachments) is shared with residents or kept to the board, and taking it out of Hunter.

The portal has no page that lists the board's email. It's read behind the scenes, by
Hunter, automations and the weekly email, so nobody is pulled into watching an inbox.
What a person does see is a thread's document on the Documents page, and these are the
choices offered there. The rules (who sees a thread, what sharing and removing do) live
in app/services/email_index.py; this module only checks who may make the choice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.models import Document, as_utc
from app.permissions import Perm, can_view_document
from app.services import email_index
from app.usecases.base import Actor, Done, NotFound, UseCaseError


@dataclass(frozen=True)
class Attachment:
    document_id: int
    title: str


@dataclass(frozen=True)
class ThreadView:
    """Where a board-email document's thread stands in Hunter."""

    thread_document_id: int
    shared_with_residents: bool
    attachments: tuple[Attachment, ...]


def _thread_key(db: Session, actor: Actor, document_id: int) -> str:
    doc = db.get(Document, document_id)
    if doc is None or not can_view_document(actor.user, doc):
        raise NotFound("There's no such document.")
    key = email_index.thread_key_of(doc)
    if key is None:
        raise NotFound("That document didn't come from the board's email.")
    return key


@dataclass(frozen=True)
class Message:
    """One email of a thread, as Hunter reads it: who wrote it and when, and its own
    words (a reply's quoted earlier messages left out)."""

    from_name: str
    from_email: str
    sent_at: datetime
    to_cc: str
    subject: str
    text: str
    portal_member: bool
    attachments: tuple[str, ...]


@dataclass(frozen=True)
class EmailThread:
    thread_document_id: int
    title: str
    messages: tuple[Message, ...]
    attachments: tuple[Attachment, ...]


def read(db: Session, actor: Actor, document_id: int) -> EmailThread:
    """The whole thread a board-email document belongs to (the thread's own document or
    one of its attachments), for someone who may read the thread's document: the board's
    email unless the board shared it with residents. Attachments are listed only where the
    person may read them."""
    doc = db.get(Document, document_id)
    if doc is None or not can_view_document(actor.user, doc):
        raise NotFound("There's no such document.")
    key = email_index.thread_key_of(doc)
    thread_doc = email_index.thread_document(db, key) if key else None
    if thread_doc is None:
        raise NotFound("That document didn't come from the board's email.")
    if not can_view_document(actor.user, thread_doc):
        # An attachment shared on its own doesn't open the thread it came with.
        raise NotFound("There's no such document.")
    rows = email_index.messages(db, key)
    return EmailThread(
        thread_document_id=thread_doc.id,
        title=thread_doc.title,
        messages=tuple(
            Message(
                from_name=e.from_name or "",
                from_email=e.from_email,
                sent_at=as_utc(e.sent_at or e.received_at),
                to_cc=e.to_cc or "",
                subject=e.subject or "",
                text=e.body if i == 0 else email_index.without_quote(e.body),
                portal_member=bool(e.from_staff),
                attachments=tuple(a.filename for a in e.attachments),
            )
            for i, e in enumerate(rows)
        ),
        attachments=tuple(
            Attachment(d.id, d.title)
            for d in email_index.thread_documents(db, key)
            if d.id != thread_doc.id and can_view_document(actor.user, d)
        ),
    )


def thread(db: Session, actor: Actor, document_id: int) -> ThreadView | None:
    """The thread a board-email document belongs to, for someone who may share it; None
    for anyone else, or a document that isn't board email."""
    doc = db.get(Document, document_id)
    if doc is None or not can_view_document(actor.user, doc):
        return None
    key = email_index.thread_key_of(doc)
    if key is None:
        return None
    try:
        actor.require(Perm.BOARD_EMAIL_SHARE)
    except UseCaseError:
        return None
    main = email_index.thread_document(db, key)
    if main is None or main.deleted_at is not None:
        return None
    return ThreadView(
        thread_document_id=main.id,
        shared_with_residents=main.role_names == email_index.RESIDENTS,
        attachments=tuple(
            Attachment(d.id, d.title)
            for d in email_index.thread_documents(db, key)
            if d.id != main.id and d.deleted_at is None
        ),
    )


def share(db: Session, actor: Actor, document_id: int, *, with_residents: bool) -> Done:
    """Share a thread and its attachments with residents, or make them board-only again."""
    actor.require(Perm.BOARD_EMAIL_SHARE)
    key = _thread_key(db, actor, document_id)
    doc = email_index.share(db, key, actor.user, residents=with_residents)
    if doc is None:
        raise UseCaseError("This thread isn't in Hunter yet.")
    db.commit()
    return Done(
        "Shared with residents: Hunter can quote it to anyone, and it's on the Documents page."
        if with_residents
        else "Board only again.",
        doc.id,
    )


def remove(db: Session, actor: Actor, document_id: int) -> Done:
    """Take a thread and its attachments out of Hunter and the Documents page for good."""
    actor.require(Perm.BOARD_EMAIL_SHARE)
    key = _thread_key(db, actor, document_id)
    if email_index.remove(db, key, actor.user) is None:
        raise UseCaseError("This thread isn't in Hunter yet.")
    db.commit()
    return Done("Taken out of Hunter and the Documents page. The emails stay in the HOA's Gmail.")
