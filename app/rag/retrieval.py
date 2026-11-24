"""Permission-filtered retrieval.

The role filter is part of the SQL query, so chunks from documents the asking
user can't read are never loaded, scored, or sent to the model.
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass

from sqlalchemy import Text, cast, exists, func, literal_column, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.embeddings import get_embedder
from app.models import Document, DocumentAccess, DocumentCategory, DocumentChunk, User
from app.permissions import visible_roles_for
from app.services.editions import Edition, about_history, edition_year, editions

log = logging.getLogger(__name__)


@dataclass
class Source:
    chunk_id: int
    document_id: int
    title: str
    page: int | None
    text: str
    score: float
    # Which edition the document is, when it has others ("older 2020 edition, replaced
    # by ..."), else its year when known ("dated 2022"). Hunter sees it in the title, so it
    # can tell which of two documents that disagree is newer; citations keep the plain
    # title.
    edition: str = ""

    @property
    def label(self) -> str:
        label = f"{self.title} (page {self.page})" if self.page else self.title
        return f"{label} [{self.edition}]" if self.edition else label


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _shared_with(roles: list[str]):
    return exists(
        select(1).where(DocumentAccess.document_id == Document.id, DocumentAccess.role.in_(roles))
    )


def permitted_chunks_query(user: User, also_visible_to: str | None = None):
    """Chunks of documents the user may read. With also_visible_to, only documents that
    role may read too (e.g. what an email to management may quote, with the asker copied)."""
    q = (
        select(DocumentChunk, Document)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(Document.status == "ready", Document.deleted_at.is_(None))
    )
    roles = visible_roles_for(user)
    if roles is not None:
        q = q.where(_shared_with(roles))
    if also_visible_to is not None:
        q = q.where(_shared_with([also_visible_to]))
    return q


# --- Keyword search ----------------------------------------------------------
# Postgres: the expression matches the GIN index in migration 0004, so keep them in step.
TSVECTOR = "to_tsvector('english', document_chunks.text)"
ENGLISH = literal_column("'english'::regconfig")


def _tsquery(query: str):
    """Any of the question's words may match (plainto_tsquery alone requires all of them)."""
    words = cast(func.plainto_tsquery(ENGLISH, query), Text)
    return func.to_tsquery(ENGLISH, func.replace(words, " & ", " | "))


_WORD = re.compile(r"[a-z0-9]+")
_STOP = set(
    "a an and are as at be but by can do does for from has have how i if in is it its may "
    "me my no not of on or our should so than that the their there these they this to "
    "us was we what when where which who why will with would you your".split()
)


def _terms(value: str) -> list[str]:
    out = []
    for w in _WORD.findall(value.lower()):
        if w in _STOP or len(w) < 2:
            continue
        for suffix in ("ing", "ed", "es", "s"):
            if len(w) > len(suffix) + 2 and w.endswith(suffix):
                w = w[: -len(suffix)]
                break
        if len(w) > 3 and w.endswith("e"):
            w = w[:-1]  # fence / fences / fencing -> fenc
        out.append(w)
    return out


def _keyword_scores(rows: list, query: str) -> list[tuple]:
    """Small BM25 over the permitted chunks, for SQLite (dev and tests)."""
    q = set(_terms(query))
    if not q:
        return []
    docs = [(c, d, Counter(_terms(c.text))) for c, d in rows]
    n = len(docs) or 1
    avg = sum(sum(tf.values()) for *_, tf in docs) / n or 1.0
    df = Counter(t for *_, tf in docs for t in q if tf[t])
    scored = []
    for c, d, tf in docs:
        length = sum(tf.values()) or 1
        score = 0.0
        for t in q:
            if tf[t]:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * length / avg))
        if score > 0:
            scored.append((c, d, score / (score + 1)))  # squash to 0..1 like the ranks below
    return scored


def _keyword(db: Session, base, query: str, k: int) -> list[tuple]:
    if db.get_bind().dialect.name == "postgresql":
        vector, tsq = literal_column(TSVECTOR), _tsquery(query)
        rank = func.ts_rank_cd(vector, tsq, 32)
        rows = db.execute(
            base.where(vector.op("@@")(tsq))
            .add_columns(rank.label("rank"))
            .order_by(rank.desc())
            .limit(k)
        )
        return [(c, d, float(r)) for c, d, r in rows]
    scored = _keyword_scores(list(db.execute(base)), query)
    scored.sort(key=lambda r: r[2], reverse=True)
    return scored[:k]


# --- Vector search -----------------------------------------------------------
def _vector(db: Session, base, qvec: list[float], name: str, k: int) -> list[tuple]:
    """Nearest passages by cosine similarity, among those embedded by the same model."""
    base = base.where(DocumentChunk.embedding_model == name)
    if db.get_bind().dialect.name == "postgresql":
        distance = DocumentChunk.embedding.cosine_distance(qvec)
        db.execute(text("SET LOCAL hnsw.ef_search = 200"))
        rows = db.execute(base.add_columns(distance.label("distance")).order_by(distance).limit(k))
        return [(chunk, doc, 1.0 - float(dist)) for chunk, doc, dist in rows]
    # SQLite (dev/tests): exact scan in Python over permitted chunks only
    scored = [(c, d, _cosine(qvec, c.embedding)) for c, d in db.execute(base) if c.embedding]
    scored.sort(key=lambda r: r[2], reverse=True)
    return scored[:k]


def _query_vector(text_: str):
    """(vector, embedder name), or (None, "") when there's no embedder or it failed."""
    embedder = get_embedder()
    if embedder is None:
        return None, ""
    try:
        return embedder.embed_query(text_), embedder.name
    except Exception as exc:  # Voyage down or slow: keyword search carries on alone
        log.warning("query embedding failed, keyword search only: %s", exc)
        return None, ""


# --- Hybrid: keyword and vector results fused by rank ---------------------------
RRF_K = 60  # reciprocal rank fusion's usual constant: rank 1 scores 1/61, rank 10 1/70


def _fuse(lists: list[list[tuple]]) -> dict[int, list]:
    """Reciprocal rank fusion: a passage's score is the sum of 1/(RRF_K + rank) over the
    lists it's in, so one found by several searches beats one found by a single search.
    Ranks, not scores, are compared, since keyword and cosine scores aren't on one scale."""
    fused: dict[int, list] = {}
    for results in lists:
        for rank, (chunk, doc, _score) in enumerate(results, start=1):
            entry = fused.setdefault(chunk.id, [chunk, doc, 0.0])
            entry[2] += 1.0 / (RRF_K + rank)
    return fused


# Where the rules live. The offering plan and board guidance mention nearly everything
# without being what a resident has to follow, so they rank like any other document.
GOVERNING = (
    "governance.declaration",
    "governance.bylaws",
    "governance.rules",
    "governance.decisions",
)


def _governing_docs(db: Session, doc_ids: set[int]) -> set[int]:
    """Of these documents, those whose main category (the taxonomy) is a governing one."""
    if not doc_ids:
        return set()
    return set(
        db.scalars(
            select(DocumentCategory.document_id).where(
                DocumentCategory.document_id.in_(doc_ids),
                DocumentCategory.primary.is_(True),
                DocumentCategory.category_key.in_(GOVERNING),
            )
        )
    )


def _prefer_current(entries, found_editions: dict[int, Edition], query: str) -> None:
    """Older editions rank lower, unless the question is about history."""
    weight = get_settings().search_older_edition_weight
    if weight >= 1 or not found_editions or about_history(query):
        return
    for entry in entries:
        edition = found_editions.get(entry[1].id)
        if edition is not None and not edition.is_current:
            entry[2] *= weight


def _without_replaced(scored, found_editions: dict[int, Edition]) -> list:
    """Passages of an older edition, when its current edition is among the results too.
    Kept, an old passage can carry a detail the new one leaves to elsewhere (a name, a
    phone number), and Hunter would pass on what's no longer true."""
    present = {d.id for _, d, _ in scored}
    keep = []
    for c, d, score in scored:
        edition = found_editions.get(d.id)
        if edition is not None and not edition.is_current and edition.current_id in present:
            continue
        keep.append((c, d, score))
    return keep


# A document that defines a term once ('References to "the Managing Agent" throughout this
# handbook mean: ...', '"Common Areas" shall mean ...') and then uses it everywhere else.
_DEFINES = re.compile(
    r"references?\s+to\s+[\"\u201c](?P<a>[^\"\u201d\n]{3,60})[\"\u201d][^.]{0,80}?\bmeans?\b"
    r"|[\"\u201c](?P<b>[^\"\u201d\n]{3,60})[\"\u201d]\s+(?:shall\s+)?"
    r"(?:means?|refers?\s+to|is\s+defined\s+as)\b",
    re.I,
)
MAX_DEFINITIONS = 2


def _term(raw: str) -> str | None:
    """The defined term as it's used in a sentence, or None for one too common to follow
    (a single word like "Home" turns up everywhere, defined or not)."""
    term = re.sub(r"^the\s+", "", " ".join(raw.split()), flags=re.I)
    return term if len(term.split()) >= 2 else None


def defined_terms(text_: str) -> list[str]:
    found = []
    for m in _DEFINES.finditer(text_):
        term = _term(m.group("a") or m.group("b"))
        if term and term not in found:
            found.append(term)
    return found


def _definitions_for(db: Session, scored) -> list[tuple]:
    """For passages that use a term their document defines in another passage, that
    passage too, so Hunter reads who "the Managing Agent" is in this document instead of
    taking a name from another one. The documents are already ones the user may read."""
    if not scored:
        return []
    have = {c.id for c, _, _ in scored}
    docs = {d.id: d for _, d, _ in scored}
    candidates = db.scalars(
        select(DocumentChunk)
        .where(
            DocumentChunk.document_id.in_(docs),
            DocumentChunk.id.not_in(have),
            DocumentChunk.text.ilike("%mean%") | DocumentChunk.text.ilike("%refer%"),
        )
        .order_by(DocumentChunk.document_id, DocumentChunk.ordinal)
    )
    by_doc: dict[int, list[tuple[str, DocumentChunk]]] = {}
    for chunk in candidates:
        for term in defined_terms(chunk.text):
            by_doc.setdefault(chunk.document_id, []).append((term, chunk))
    extra: list[tuple] = []
    for c, d, score in scored:
        for term, chunk in by_doc.get(d.id, []):
            if chunk.id in have or len(extra) >= MAX_DEFINITIONS:
                continue
            if re.search(rf"\b{re.escape(term)}\b", c.text, re.I):
                have.add(chunk.id)
                extra.append((chunk, d, score))
    return extra


def _hybrid(
    db: Session,
    base,
    query: str,
    k: int,
    min_score: float,
    history,
    rewrite: bool,
    found_editions: dict[int, Edition],
) -> list[tuple]:
    from app.rag.rewrite import rewrite_question

    s = get_settings()
    n = max(s.search_candidates, k)
    found = rewrite_question(db, query, history) if rewrite else None
    lists = [_keyword(db, base, query, n)]
    if found and found.keywords:
        lists.append(_keyword(db, base, found.keywords, n))
    qvec, name = _query_vector(found.question if found else query)
    if qvec is not None:
        lists.append([r for r in _vector(db, base, qvec, name, n) if r[2] >= min_score])
    fused = _fuse([x for x in lists if x])
    if not fused:
        return []
    boost = s.search_governing_boost
    if boost > 1:
        governing = _governing_docs(db, {d.id for _, d, _ in fused.values()})
        for entry in fused.values():
            if entry[1].id in governing:
                entry[2] *= boost
    _prefer_current(fused.values(), found_editions, query)
    ranked = sorted(fused.values(), key=lambda e: e[2], reverse=True)[:k]
    top = ranked[0][2]
    return [(c, d, score / top) for c, d, score in ranked]  # 1.0 for the best


def retrieve(
    db: Session,
    user: User,
    query: str,
    *,
    k: int | None = None,
    min_score: float | None = None,
    also_visible_to: str | None = None,
    history: list[dict] | None = None,
    rewrite: bool = True,
) -> list[Source]:
    """The passages to answer `query` from, best first, among documents the user may read.

    history (earlier turns) helps the rewrite make sense of a follow-up question; rewrite
    False searches the words as given."""
    s = get_settings()
    k = k or s.rag_top_k
    base = permitted_chunks_query(user, also_visible_to)
    min_score = s.rag_min_score if min_score is None else min_score
    found_editions = editions(db, user)
    if s.retrieval == "hybrid":
        scored = _hybrid(db, base, query, k, min_score, history, rewrite, found_editions)
    elif s.retrieval == "keyword":
        # Any matching passage counts; the ranking decides which k go to the model.
        scored = _keyword(db, base, query, k)
    else:
        qvec, name = _query_vector(query)
        scored = [] if qvec is None else _vector(db, base, qvec, name, k)
        scored = [r for r in scored if r[2] >= min_score]
    if s.retrieval != "hybrid":
        entries = [list(r) for r in scored]
        _prefer_current(entries, found_editions, query)
        scored = sorted(entries, key=lambda e: e[2], reverse=True)
    if not about_history(query):
        scored = _without_replaced(scored, found_editions)
    scored = list(scored) + _definitions_for(db, scored)

    def note(doc: Document) -> str:
        edition = found_editions.get(doc.id)
        if edition:
            return edition.note()
        year = edition_year(doc)
        return f"dated {year}" if year else ""

    return [
        Source(c.id, d.id, d.title, c.page, c.text, round(score, 4), note(d))
        for c, d, score in scored
    ]
