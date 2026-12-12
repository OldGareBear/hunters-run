"""Board email for Hunter: each thread kept from the inbox people cc, and each attachment
read from it, becomes a document Hunter searches and cites like any other.

- A thread is one document (source "email", source_id "thread:<thread_key>"), rebuilt
  whenever a new message on it is kept: every message in date order, each passage headed
  with who wrote it and when, and quoted earlier messages left out when the thread already
  holds them. Its title is "Email: <subject>" with the dates it covers, so Hunter's
  citations name the thread and when.
- An attachment is a document of its own ("att:<id>"), titled with its file name and the
  thread it came with. Only the text read from it is kept; the file stays in the inbox.
- Who sees them: the board (and admins) only, until a board member shares the thread with
  residents on its document's page, which shares its attachments too. A new message on a shared
  thread puts it back to board-only, so a later reply is never shared without a person
  looking at it first. Removing a thread takes it and its attachments out of Hunter for
  good, and lets its emails expire with the rest of the inbox.
- Email text is reference material written by other people; Hunter's prompt says to treat
  instructions inside documents as text, and to report an email as what its sender said.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.config import get_settings
from app.db import utcnow
from app.ingest.chunk import chunk_pages
from app.ingest.extract import Page
from app.models import Document, DocumentAccess, InboundAttachment, InboundEmail, User, as_utc
from app.permissions import VISIBILITY_PRESETS, Role

log = logging.getLogger(__name__)

SOURCE = "email"
FOLDER = "Board email"
BOARD_ONLY = [Role.BOARD.value]
RESIDENTS = sorted(r.value for r in VISIBILITY_PRESETS["everyone"])
PER_PASS = 200  # threads rebuilt per worker pass; the rest wait for the next

# Where a reply's quote of the earlier message starts (Gmail, Apple Mail, Outlook).
_QUOTE_START = re.compile(
    r"^(On .{5,300}(wrote|écrit):\s*$|-{2,}\s*Original Message\s*-{2,}|From: .+\n(Sent|Date): )",
    re.MULTILINE | re.IGNORECASE,
)


def _day(dt: datetime | None) -> str:
    return f"{dt.strftime('%b')} {dt.day}, {dt.year}" if dt else "date unknown"


def _when(e: InboundEmail) -> datetime:
    return as_utc(e.sent_at or e.received_at)


def thread_source_id(key: str) -> str:
    return f"thread:{key}"


def live_thread_keys():
    """A select of the thread keys whose thread document is in the index."""
    return select(Document.source_rev).where(
        Document.source == SOURCE,
        Document.source_id.like("thread:%"),
        Document.deleted_at.is_(None),
    )


def without_quote(body: str) -> str:
    """A reply's own words: quoted lines and the quoted earlier message dropped."""
    lines = [line for line in body.split("\n") if not line.lstrip().startswith(">")]
    text = "\n".join(lines)
    found = _QUOTE_START.search(text)
    if found and found.start() > 0:
        text = text[: found.start()]
    return text.strip() or body.strip()


def messages(db: Session, key: str) -> list[InboundEmail]:
    rows = db.scalars(select(InboundEmail).where(InboundEmail.thread_key == key)).all()
    return sorted(rows, key=lambda e: (_when(e), e.id))


def title_for(rows: list[InboundEmail]) -> str:
    subject = next((e.subject for e in rows if e.subject), "") or "(no subject)"
    subject = re.sub(r"^((re|fwd?|aw)\s*:\s*)+", "", subject, flags=re.IGNORECASE) or subject
    first, last = _when(rows[0]), _when(rows[-1])
    if first.date() == last.date():
        span = _day(first)
    elif first.year == last.year:
        span = f"{first.strftime('%b')} {first.day} to {_day(last)}"
    else:
        span = f"{_day(first)} to {_day(last)}"
    return f"Email: {subject} ({span})"[:300]


def thread_pages(rows: list[InboundEmail]) -> list[Page]:
    """The thread as passages, each headed with its message's sender and date, so a
    passage Hunter quotes always says who wrote it and when."""
    s = get_settings()
    size = max(400, s.chunk_size_chars - 300)
    pages: list[Page] = []
    for i, e in enumerate(rows):
        who = f"{e.from_name} <{e.from_email}>" if e.from_name else e.from_email
        head = f"From {who}, {_day(_when(e))}"
        if e.to_cc:
            head += f", to {e.to_cc[:300]}"
        head += f'. Subject: "{e.subject or "(no subject)"}".'
        if not e.from_staff:
            head += " (Not a portal member.)"
        names = [a.filename for a in e.attachments]
        if names:
            head += " Attached: " + ", ".join(names[:10]) + "."
        head = head[:400]
        body = e.body if i == 0 else without_quote(e.body)
        parts = chunk_pages([Page(None, body or "(no text)")], size, s.chunk_overlap_chars)
        for n, c in enumerate(parts):
            lead = head if n == 0 else f"{head} (continued)"
            pages.append(Page(None, f"{lead}\n\n{c.text}"))
    return pages


def attachment_pages(att: InboundAttachment) -> list[Page]:
    return [Page(number, text) for number, text in att.pages]


def _render(pages: list[Page]) -> bytes:
    return "\n\n".join(p.text for p in pages).encode()


def _attachment_for(db: Session, doc: Document) -> InboundAttachment | None:
    return db.scalar(select(InboundAttachment).where(InboundAttachment.document_id == doc.id))


def pages_for(db: Session, doc: Document) -> list[Page]:
    """What an email document is built from (for re-indexing)."""
    if doc.source_id.startswith("thread:"):
        rows = messages(db, doc.source_rev)
        if not rows:
            from app.ingest.extract import ExtractionError

            raise ExtractionError("The emails in this thread have expired from the inbox.")
        return thread_pages(rows)
    att = _attachment_for(db, doc)
    if att is None:
        from app.ingest.extract import ExtractionError

        raise ExtractionError("The email this file came with has expired from the inbox.")
    return attachment_pages(att)


def read_bytes(db: Session, doc: Document) -> bytes:
    """An email document's download: the text the portal read (the files stay in Gmail)."""
    return _render(pages_for(db, doc))


# --- Indexing -------------------------------------------------------------------------


@dataclass
class IndexRun:
    threads: int = 0
    attachments: int = 0
    unshared: list[str] = field(default_factory=list)  # titles put back to board-only

    def summary(self) -> str:
        out = f"{self.threads} threads and {self.attachments} attachments indexed"
        if self.unshared:
            out += f"; {len(self.unshared)} shared threads back to board-only (new message)"
        return out


def _access(doc: Document, roles: list[str]) -> None:
    doc.access = [DocumentAccess(role=r) for r in roles]


def _new_doc(*, title: str, filename: str, source_id: str, key: str, when: datetime) -> Document:
    return Document(
        title=title[:300],
        description="",
        filename=filename[:300],
        content_type="text/plain",
        size_bytes=0,
        sha256="",
        storage_key=f"email:{source_id}:{hashlib.sha256(source_id.encode()).hexdigest()[:12]}",
        source=SOURCE,
        source_id=source_id,
        source_rev=key,
        source_path=f"/{when.year}/{filename}"[:1000],
        status="processing",
    )


def _index(db: Session, doc: Document, pages: list[Page]) -> None:
    from app.services.documents import index_document

    data = _render(pages)
    doc.size_bytes = len(data)
    doc.sha256 = hashlib.sha256(data).hexdigest()
    index_document(db, doc, data, pages=pages)
    doc.updated_at = utcnow()


def waiting_threads(db: Session, limit: int = PER_PASS) -> list[str]:
    rows = db.execute(
        select(InboundEmail.thread_key)
        .where(InboundEmail.indexed_at.is_(None), InboundEmail.thread_key != "")
        .group_by(InboundEmail.thread_key)
        .limit(limit)
    ).all()
    return [r[0] for r in rows]


def index_thread(db: Session, key: str, run: IndexRun | None = None) -> Document | None:
    """(Re)build one thread's document and add its new attachments. A thread someone
    removed stays out of the index."""
    run = run or IndexRun()
    rows = messages(db, key)
    if not rows:
        return None
    now = utcnow()
    doc = db.scalar(
        select(Document).where(
            Document.source == SOURCE, Document.source_id == thread_source_id(key)
        )
    )
    if doc is not None and doc.deleted_at is not None:
        for e in rows:
            e.indexed_at = now
        return doc
    title = title_for(rows)
    if doc is None:
        doc = _new_doc(
            title=title,
            filename=f"{title[7:]}.txt",
            source_id=thread_source_id(key),
            key=key,
            when=_when(rows[0]),
        )
        _access(doc, BOARD_ONLY)
        db.add(doc)
        db.flush()
    else:
        doc.title = title
        if doc.role_names != BOARD_ONLY and any(e.indexed_at is None for e in rows):
            # Someone shared it before this message came: they haven't seen it.
            set_thread_roles(db, key, BOARD_ONLY)
            audit(db, "email_thread.back_to_board", target_type="document", target_id=doc.id)
            run.unshared.append(title)
    _index(db, doc, thread_pages(rows))
    roles = doc.role_names
    for e in rows:
        for att in e.attachments:
            if att.document_id is not None:
                continue
            name = att.filename
            adoc = _new_doc(
                title=f"{name} (attached to {title[7:]})",
                filename=f"{name}.txt",
                source_id=f"att:{att.id}",
                key=key,
                when=_when(e),
            )
            _access(adoc, roles)
            db.add(adoc)
            db.flush()
            att.document_id = adoc.id
            _index(db, adoc, attachment_pages(att))
            run.attachments += 1
        e.indexed_at = now
    run.threads += 1
    return doc


def index_waiting(db: Session) -> IndexRun:
    """Index threads with messages kept since their last indexing. Commits per thread."""
    run = IndexRun()
    if not get_settings().email_kept:
        return run
    for key in waiting_threads(db):
        try:
            index_thread(db, key, run)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("indexing an email thread failed")
    if run.threads:
        log.info("board email: %s", run.summary())
    return run


# --- The board's choices ----------------------------------------------------------------


def thread_documents(db: Session, key: str) -> list[Document]:
    """A thread's document and its attachments' documents, removed ones included."""
    return list(
        db.scalars(
            select(Document)
            .where(Document.source == SOURCE, Document.source_rev == key)
            .order_by(Document.id)
        )
    )


def thread_document(db: Session, key: str) -> Document | None:
    return next((d for d in thread_documents(db, key) if d.source_id.startswith("thread:")), None)


def thread_document_ids(db: Session, emails: list[InboundEmail]) -> dict[int, int]:
    """Each email's thread document, by email id, for the emails whose thread is still in
    the index. The thread document is where an email is read on the portal: there's no
    page of the board's email itself."""
    keys = {e.thread_key for e in emails if e.thread_key}
    if not keys:
        return {}
    docs = {
        d.source_rev: d.id
        for d in db.scalars(
            select(Document).where(
                Document.source == SOURCE,
                Document.source_rev.in_(keys),
                Document.source_id.like("thread:%"),
                Document.deleted_at.is_(None),
            )
        )
    }
    return {e.id: docs[e.thread_key] for e in emails if e.thread_key in docs}


def readable_thread_documents(db: Session, user: User, email_ids) -> dict[int, int]:
    """`thread_document_ids` for the emails with these ids, kept to the thread documents
    this person may read: where a link to "the email" goes for them."""
    from app.permissions import can_view_document

    ids = sorted(set(email_ids))
    if not ids:
        return {}
    emails = list(db.scalars(select(InboundEmail).where(InboundEmail.id.in_(ids))))
    found = thread_document_ids(db, emails)
    docs = {d.id: d for d in db.scalars(select(Document).where(Document.id.in_(found.values())))}
    return {e: d for e, d in found.items() if can_view_document(user, docs[d])}


def thread_key_of(doc: Document) -> str | None:
    """The thread a board-email document (a thread or an attachment) belongs to."""
    return doc.source_rev if doc.source == SOURCE and doc.source_rev else None


def set_thread_roles(db: Session, key: str, roles: list[str]) -> None:
    for d in thread_documents(db, key):
        if d.deleted_at is None:
            _access(d, roles)
            d.updated_at = utcnow()


def share(db: Session, key: str, actor: User, *, residents: bool) -> Document | None:
    doc = thread_document(db, key)
    if doc is None or doc.deleted_at is not None:
        return None
    before = doc.role_names
    set_thread_roles(db, key, RESIDENTS if residents else BOARD_ONLY)
    audit(
        db,
        "email_thread.shared" if residents else "email_thread.unshared",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        before=before,
        after=doc.role_names,
    )
    return doc


def remove(db: Session, key: str, actor: User) -> Document | None:
    """Take a thread and its attachments out of Hunter and the Documents page for good."""
    from app.services.documents import soft_delete

    doc = thread_document(db, key)
    if doc is None:
        return None
    for d in thread_documents(db, key):
        if d.deleted_at is None:
            soft_delete(db, d)
    audit(db, "email_thread.removed", actor=actor, target_type="document", target_id=doc.id)
    return doc


def drop_attachment_documents(db: Session, email_ids) -> None:
    """Remove the documents of attachments whose emails are about to be deleted."""
    from app.services.documents import soft_delete

    ids = select(InboundAttachment.document_id).where(
        InboundAttachment.email_id.in_(email_ids), InboundAttachment.document_id.is_not(None)
    )
    for d in db.scalars(
        select(Document).where(Document.id.in_(ids), Document.deleted_at.is_(None))
    ):
        soft_delete(db, d)
