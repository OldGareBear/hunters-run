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

from sqlalchemy.orm import Session

from app.models import Document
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
