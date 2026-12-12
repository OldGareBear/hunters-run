"""Document upload, indexing, visibility changes and deletion."""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Iterable

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.embeddings import EmbeddingError, get_embedder
from app.ingest.chunk import chunk_pages
from app.ingest.extract import ExtractionError, extract_pages, sniff_content_type
from app.models import Document, DocumentAccess, DocumentChunk, User
from app.permissions import SHAREABLE_ROLES, Role
from app.services import editions
from app.storage import get_storage

log = logging.getLogger(__name__)


class DocumentError(Exception):
    pass


def clean_roles(roles: Iterable[str]) -> list[str]:
    allowed = {r.value for r in SHAREABLE_ROLES}
    picked = sorted({r for r in roles if r in allowed})
    if not picked:
        raise DocumentError("Choose at least one group who can see this document.")
    return picked


def create_document(
    db: Session,
    *,
    uploader: User,
    title: str,
    description: str,
    filename: str,
    data: bytes,
    declared_type: str | None,
    roles: Iterable[str],
) -> Document:
    s = get_settings()
    if not data:
        raise DocumentError("The file is empty.")
    if len(data) > s.max_upload_mb * 1024 * 1024:
        raise DocumentError(f"Files can be at most {s.max_upload_mb} MB.")
    role_list = clean_roles(roles)
    # Non-admins can't create a document they themselves couldn't see.
    if Role(uploader.role) != Role.ADMIN and uploader.role not in role_list:
        raise DocumentError("Include your own group in who can see this document.")
    try:
        content_type = sniff_content_type(filename, data, declared_type)
    except ExtractionError as exc:
        raise DocumentError(str(exc)) from exc

    safe_name = filename.replace("/", "_").replace("\\", "_")[-200:] or "document"
    doc = Document(
        title=(title.strip() or safe_name)[:300],
        description=description.strip()[:2000],
        filename=safe_name,
        content_type=content_type,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        storage_key=f"{uuid.uuid4().hex}",
        status="processing",
        uploaded_by_id=uploader.id,
        access=[DocumentAccess(role=r) for r in role_list],
    )
    db.add(doc)
    db.flush()
    get_storage().put(doc.storage_key, data, content_type)
    index_document(db, doc, data)
    return doc


def read_bytes(doc: Document) -> bytes:
    """The document's file: from its document store for synced documents, else storage.

    A store's file is fetched by id, wherever it is now. If it has moved to a folder
    with another audience since the last sync, its new contents must not be indexed
    under the old one, so that is an error until the sync catches up.
    """
    if doc.source == "email":
        from sqlalchemy.orm import object_session

        from app.services import email_index

        return email_index.read_bytes(object_session(doc), doc)
    if doc.from_store:
        from sqlalchemy.orm import object_session

        from app.stores import StoreError, store_for

        store = store_for(object_session(doc), doc.source)
        if store is None:
            raise StoreError("The document store this file came from isn't connected now")
        data, meta = store.download_with_meta(doc.source_id)
        if store.roles_for(meta.path_lower) != doc.role_names:
            raise StoreError(f"The file has moved in {store.title} since the last check")
        return data
    return get_storage().get(doc.storage_key)


def embed_text(doc: Document, text: str) -> str:
    """What gets embedded for a passage: the title first, so short passages keep their
    context."""
    return f"{doc.title}\n\n{text}"


def index_document(
    db: Session, doc: Document, data: bytes | None = None, *, pages: list | None = None
) -> None:
    """(Re)build the chunks and embeddings for a document. `pages` skips reading the file
    (board email arrives already read: app/services/email_index.py)."""
    s = get_settings()
    if pages is None and data is None and doc.source != "email":
        data = read_bytes(doc)
    db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc.id))
    try:
        if pages is None and doc.source == "email":
            from app.services import email_index

            pages = email_index.pages_for(db, doc)
        if pages is None:
            pages = extract_pages(data, doc.content_type)
        chunks = chunk_pages(pages, s.chunk_size_chars, s.chunk_overlap_chars)
        if not chunks:
            raise ExtractionError("No text could be extracted from this file.")
        embedder = get_embedder()
        vectors: list = [None] * len(chunks)
        if embedder is not None:
            try:
                vectors = embedder.embed_documents([embed_text(doc, c.text) for c in chunks])
            except EmbeddingError as exc:
                # Keyword search works without them; the worker embeds them later.
                log.warning("document %s: embeddings left for later: %s", doc.id, exc)
                embedder = None
    except ExtractionError as exc:
        doc.status, doc.error = "failed", str(exc)
        return
    except Exception as exc:
        log.exception("indexing document %s failed", doc.id)
        doc.status, doc.error = "failed", f"Indexing failed: {type(exc).__name__}"
        return
    for c, vec in zip(chunks, vectors, strict=True):
        db.add(
            DocumentChunk(
                document_id=doc.id,
                ordinal=c.ordinal,
                page=c.page,
                text=c.text,
                embedding=vec,
                embedding_model=embedder.name if embedder and vec is not None else "",
            )
        )
    doc.page_count = max((p.number or 0) for p in pages) or None
    editions.note_text(doc, [c.text for c in chunks])
    doc.status, doc.error = "ready", ""


def set_visibility(db: Session, doc: Document, roles: Iterable[str], actor: User) -> list[str]:
    role_list = clean_roles(roles)
    if Role(actor.role) != Role.ADMIN and actor.role not in role_list:
        raise DocumentError("You can't remove your own group's access; ask an administrator.")
    doc.access = [DocumentAccess(role=r) for r in role_list]
    doc.updated_at = utcnow()
    return role_list


def soft_delete(db: Session, doc: Document) -> None:
    """Hide immediately and remove indexed text; an uploaded file is purged too.

    The portal never deletes anything in Dropbox."""
    doc.deleted_at = utcnow()
    db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc.id))
    if doc.source != "upload":
        return
    try:
        get_storage().delete(doc.storage_key)
    except Exception:  # pragma: no cover - storage hiccup shouldn't block the delete
        log.exception("could not purge stored file for document %s", doc.id)


def list_visible(
    db: Session, user: User, limit: int | None = None, *, leave_out: tuple[str, ...] = ()
) -> list[Document]:
    """The documents this person may read, newest first (the first `limit`, if given),
    leaving out documents from the sources in `leave_out`."""
    q = (
        select(Document)
        .where(Document.deleted_at.is_(None))
        .order_by(Document.created_at.desc(), Document.id.desc())
    )
    if leave_out:
        q = q.where(Document.source.not_in(leave_out))
    if Role(user.role) != Role.ADMIN:
        q = q.where(
            Document.id.in_(
                select(DocumentAccess.document_id).where(DocumentAccess.role == user.role)
            )
        )
    if limit is not None:
        q = q.limit(limit)
    return list(db.scalars(q))
