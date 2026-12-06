"""Read use cases for the document library: list what someone may read, look one up,
and search the passages they may read.

Each person sees only the documents shared with their role (an admin sees all); the
rules live in app/services/documents.py and app/rag/retrieval.py, and every use case
here goes through them, so no client can widen what it returns.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.orm import Session

from app.models import Document
from app.rag.retrieval import retrieve
from app.services import documents as doc_service
from app.usecases.base import Actor, NotFound, UseCaseError

MAX_RESULTS = 20


@dataclass(frozen=True)
class DocumentView:
    id: int
    title: str
    description: str
    filename: str
    content_type: str
    status: str  # processing | ready | failed
    page_count: int | None
    doc_date: date | None
    categories: tuple[str, ...]
    added_at: datetime

    @classmethod
    def of(cls, doc: Document) -> DocumentView:
        return cls(
            id=doc.id,
            title=doc.title,
            description=doc.description or "",
            filename=doc.filename,
            content_type=doc.content_type,
            status=doc.status,
            page_count=doc.page_count,
            doc_date=doc.doc_date,
            categories=tuple(doc.category_keys),
            added_at=doc.created_at,
        )


@dataclass(frozen=True)
class Passage:
    """A piece of a document that matched a search, best first."""

    document_id: int
    title: str
    page: int | None
    text: str
    score: float  # higher is a closer match
    edition: str  # "dated 2022", or which edition when there are several


def list_documents(db: Session, actor: Actor) -> tuple[DocumentView, ...]:
    """Every document the person may read, newest first."""
    return tuple(DocumentView.of(d) for d in doc_service.list_visible(db, actor.user))


def get_document(db: Session, actor: Actor, document_id: int) -> DocumentView:
    for doc in doc_service.list_visible(db, actor.user):
        if doc.id == document_id:
            return DocumentView.of(doc)
    # The same answer whether it doesn't exist or isn't shared with them, so the
    # library can't be probed for documents someone may not see.
    raise NotFound("That document isn't in your library.")


def search(db: Session, actor: Actor, query: str, *, limit: int = 8) -> tuple[Passage, ...]:
    """The passages that best match `query`, among documents the person may read.

    The words are searched as given: the caller (a person, or their own assistant) has
    already put the question the way they mean it."""
    query = " ".join(query.split())
    if not query:
        raise UseCaseError("Enter something to search for.")
    if not 1 <= limit <= MAX_RESULTS:
        raise UseCaseError(f"Ask for between 1 and {MAX_RESULTS} results.")
    found = retrieve(db, actor.user, query, k=limit, rewrite=False)
    return tuple(Passage(s.document_id, s.title, s.page, s.text, s.score, s.edition) for s in found)
