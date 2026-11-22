"""Embed the passages that don't yet have a vector from the embedder in use.

That's every passage right after a switch to Voyage, and later any document indexed while
Voyage was down. The worker does EMBED_PER_PASS of them each pass; the "embed" task and
`python -m app.cli embed` keep going until all are done or the time runs out. Search uses
each passage's vector as soon as it's saved, so answers get better as this runs.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.embeddings import EmbeddingError, get_embedder
from app.models import Document, DocumentChunk
from app.services.documents import embed_text

log = logging.getLogger(__name__)

BATCH = 96  # passages saved per commit


@dataclass
class Embedded:
    done: int = 0
    left: int = 0
    tokens: int = 0
    error: str = ""

    def summary(self) -> str:
        text = f"embedded {self.done} passages, {self.left} left"
        if self.tokens:
            text += f", {self.tokens} Voyage tokens"
        return f"{text}; stopped: {self.error}" if self.error else text


def _waiting(name: str):
    return (
        select(DocumentChunk, Document)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(
            Document.deleted_at.is_(None),
            or_(DocumentChunk.embedding_model != name, DocumentChunk.embedding.is_(None)),
        )
        .order_by(DocumentChunk.id)
    )


def waiting_count(db: Session) -> int:
    embedder = get_embedder()
    if embedder is None:
        return 0
    waiting = _waiting(embedder.name).with_only_columns(DocumentChunk.id).order_by(None)
    return db.scalar(select(func.count()).select_from(waiting.subquery())) or 0


def embed_waiting(db: Session, *, limit: int | None = None, seconds: float | None = None):
    """Embed up to `limit` waiting passages (all of them when None), committing each batch,
    and stop early after `seconds`."""
    embedder = get_embedder()
    result = Embedded()
    if embedder is None:
        return result
    start = time.monotonic()
    used_before = getattr(embedder, "tokens_used", 0)
    while limit is None or result.done < limit:
        if seconds is not None and time.monotonic() - start > seconds:
            break
        size = BATCH if limit is None else min(BATCH, limit - result.done)
        rows = db.execute(_waiting(embedder.name).limit(size)).all()
        if not rows:
            break
        try:
            vectors = embedder.embed_documents([embed_text(d, c.text) for c, d in rows])
        except EmbeddingError as exc:
            db.rollback()
            result.error = str(exc)
            log.warning("embedding passages stopped: %s", exc)
            break
        for (chunk, _doc), vec in zip(rows, vectors, strict=True):
            chunk.embedding = vec
            chunk.embedding_model = embedder.name
        db.commit()
        result.done += len(rows)
    result.tokens = getattr(embedder, "tokens_used", 0) - used_before
    result.left = waiting_count(db)
    return result
