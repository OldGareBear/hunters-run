"""Editions: when a document has been replaced by a newer version of itself.

Associations keep old copies on purpose ("Handbook, 2020" beside "Handbook 2026"), and the
history is worth having: "when did this rule start?" But day to day, Hunter should answer
from the newest one. Nothing has to be marked by hand, and volunteer boards name and file
things however they like, so two documents are editions of one another when either

- their titles match once years and words like "revised" or "copy" are taken out, and
  they're in the same kind of document (the taxonomy), or
- most of their text is the same (a "Homeowners Manual" filed with the bylaws and a
  "Handbook 2026" in another folder), whatever they're called or wherever they sit.

The one with the latest year is the current edition. The year comes from the title or
file name, else from the document's own words ("Revised March 2022" on its cover), else
its date, else its folder path. A date the board set by hand comes first. Without any of
these, a document isn't treated as an edition of anything; setting its date fixes that.

Series that are meant to pile up (minutes, statements, letters, applications) are never
editions of each other, even when their titles match.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Document, DocumentAccess, DocumentChunk, User, as_utc
from app.permissions import visible_roles_for

# Kinds of documents where each one stands alone, however alike the titles.
SERIES = ("meetings", "finance.statements", "communications", "architecture", "legal")

_YEAR = re.compile(r"(?<!\d)(19[5-9]\d|20\d\d)(?!\d)")
_EXTENSION = re.compile(r"\.[a-z0-9]{2,5}$")
_NOISE = re.compile(
    r"\b(?:v(?:er(?:sion)?)?\s*\d+(?:\.\d+)*|rev(?:ision|ised)?|edition|ed|updated?|"
    r"amended|restated|current|latest|new|old|final|draft|master|copy|of|the|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b"
)


# The same, by title, for a document the taxonomy hasn't sorted yet.
_SERIES_TITLE = re.compile(
    r"\b(?:minutes|agenda|notice|statement|invoice|letter|newsletter|application)s?\b",
    re.IGNORECASE,
)


def _is_series(category: str, title: str) -> bool:
    if _SERIES_TITLE.search(title):
        return True
    return any(category == s or category.startswith(s + ".") for s in SERIES)


def family_key(title: str) -> str:
    """The title with years, dates and version words taken out: "Community Handbook,
    2020" and "Community_Handbook_2026" both become "community handbook"."""
    text = _EXTENSION.sub("", title.strip().lower())
    text = re.sub(r"[_\-,.;:()\[\]/]+", " ", text)
    text = _YEAR.sub(" ", text)
    text = re.sub(r"\b\d{1,2}\b", " ", text)  # day or month numbers left by a date
    text = _NOISE.sub(" ", text)
    return " ".join(text.split())


def edition_year(doc: Document) -> int | None:
    """The year of this edition: a date the board set by hand, else the latest year in its
    title or file name, else one its own text gives (text_year), else its date, else the
    latest in its folder path (a year folder may only say when it was filed)."""
    if doc.sorted_by == "manual" and doc.doc_date:
        return doc.doc_date.year
    years = [int(y) for y in _YEAR.findall(f"{doc.title} {doc.filename}")]
    if years:
        return max(years)
    if doc.text_year:
        return doc.text_year
    if doc.doc_date:
        return doc.doc_date.year
    years = [int(y) for y in _YEAR.findall(doc.source_path or "")]
    return max(years) if years else None


# --- What the document says about itself, and what it says ---------------------------
# A year next to words like these, on the first pages, is the edition's own date.
_DATED = re.compile(
    r"\b(?:revised|revision|rev\.|updated|update|effective|adopted|amended|approved|"
    r"published|edition|issued|copyright|\(c\)|©)\W{0,3}(?:[a-z]+\.?\W{1,3}){0,3}?"
    r"(?:\d{1,2}\W{1,3})?(19[5-9]\d|20\d\d)(?!\d)",
    re.IGNORECASE,
)
_YEAR_EDITION = re.compile(r"(?<!\d)(19[5-9]\d|20\d\d)\s+(?:edition|revision|update)\b", re.I)
FIRST_PASSAGES = 3


def year_in_text(passages: list[str], *, latest: int) -> int | None:
    """The edition's year as its own first pages give it ("Revised March 2022", "2022
    Edition"), else the latest year on its first page. Years after `latest` (a rule that
    runs "through 2030") don't count."""
    opening = passages[:FIRST_PASSAGES]
    found = [
        int(y)
        for text in opening
        for pattern in (_DATED, _YEAR_EDITION)
        for y in pattern.findall(text)
    ]
    if not found and opening:
        found = [int(y) for y in _YEAR.findall(opening[0])]
    found = [y for y in found if y <= latest]
    return max(found) if found else None


# Fingerprints: the smallest hashes of the document's runs of SHINGLE words. Two editions
# that keep most of their wording share most of them; documents that only cover the same
# subject share almost none. KEEP of them estimate how much text two documents share.
SHINGLE = 5
KEEP = 200
_MIN_WORDS = 150  # shorter than this, there's too little text to tell copies apart
_WORD = re.compile(r"[a-z0-9]+")


def _hash(text: str) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode(), digest_size=8).digest()) >> 1


def fingerprint(passages: Iterable[str]) -> list[int]:
    """A short summary of the text that two editions share most of (empty for a document
    too short to compare). Passages overlap a little; repeated runs count once."""
    words = _WORD.findall(" ".join(passages).lower())
    if len(words) < _MIN_WORDS:
        return []
    runs = {_hash(" ".join(words[i : i + SHINGLE])) for i in range(len(words) - SHINGLE + 1)}
    return sorted(runs)[:KEEP]


def shared(a: list[int], b: list[int]) -> float:
    """About what share of their combined text two documents have in common (0 to 1)."""
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    if len(sa & sb) < 4:
        return 0.0
    union = sorted(sa | sb)[: min(KEEP, len(sa), len(sb))]
    return sum(1 for h in union if h in sa and h in sb) / len(union)


def read_text(db: Session, doc: Document) -> None:
    """Note the document's fingerprint and own year from its passages: when it's indexed,
    and for documents indexed before there were fingerprints (fill_missing)."""
    passages = list(
        db.scalars(
            select(DocumentChunk.text)
            .where(DocumentChunk.document_id == doc.id)
            .order_by(DocumentChunk.ordinal)
        )
    )
    note_text(doc, passages)


def note_text(doc: Document, passages: list[str]) -> None:
    from app.services.events import local_today

    doc.fingerprint = fingerprint(passages)
    doc.text_year = year_in_text(passages, latest=local_today().year + 1)


def fill_missing(db: Session, *, limit: int = 100) -> int:
    """Fingerprint documents indexed before there were fingerprints, `limit` a pass."""
    docs = list(
        db.scalars(
            select(Document)
            .where(
                Document.status == "ready",
                Document.deleted_at.is_(None),
                Document.fingerprint.is_(None),
            )
            .limit(limit)
        )
    )
    for doc in docs:
        read_text(db, doc)
    return len(docs)


@dataclass(frozen=True)
class Edition:
    year: int
    # The newest edition of the same document, and its year.
    current_id: int
    current_title: str
    current_year: int
    is_current: bool

    def note(self) -> str:
        """How Hunter is told which edition a passage comes from."""
        if self.is_current:
            return f"current edition, {self.year}"
        return (
            f"older {self.year} edition, replaced by the {self.current_year} edition "
            f'"{self.current_title}"'
        )


def editions(db: Session, user: User | None = None) -> dict[int, Edition]:
    """Every document (that `user` may read, if given) that has another edition, by id."""
    # Board email isn't a document with editions: two threads alike are two threads.
    q = select(Document).where(
        Document.status == "ready", Document.deleted_at.is_(None), Document.source != "email"
    )
    roles = visible_roles_for(user) if user is not None else None
    if roles is not None:
        q = q.where(
            select(1)
            .where(DocumentAccess.document_id == Document.id, DocumentAccess.role.in_(roles))
            .exists()
        )
    dated: list[tuple[int, Document]] = []
    for doc in db.scalars(q):
        if _is_series(doc.primary_category, doc.title):
            continue
        year = edition_year(doc)
        if year is not None:
            dated.append((year, doc))

    # Join documents into families: by title within a kind of document, and by text.
    parent = list(range(len(dated)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    by_title: dict[tuple[str, str], int] = {}
    for i, (_, doc) in enumerate(dated):
        key = family_key(doc.title)
        if key:
            group = (doc.primary_category.split(".", 1)[0], key)
            parent[root(i)] = root(by_title.setdefault(group, i))
    threshold = get_settings().edition_shared_text
    prints = [doc.fingerprint or [] for _, doc in dated]
    for i in range(len(dated)):
        if not prints[i]:
            continue
        for j in range(i + 1, len(dated)):
            if prints[j] and root(i) != root(j) and shared(prints[i], prints[j]) >= threshold:
                parent[root(j)] = root(i)
    families: dict[int, list[tuple[int, Document]]] = {}
    for i, member in enumerate(dated):
        families.setdefault(root(i), []).append(member)

    out: dict[int, Edition] = {}
    for members in families.values():
        if len({year for year, _ in members}) < 2:
            continue  # copies of one edition (a PDF and its Word file), not versions
        newest = max(year for year, _ in members)
        current = max(
            (d for year, d in members if year == newest),
            key=lambda d: (as_utc(d.updated_at), d.id),
        )
        for year, doc in members:
            out[doc.id] = Edition(
                year=year,
                current_id=current.id,
                current_title=current.title,
                current_year=newest,
                is_current=year == newest,
            )
    return out


# Questions about what used to apply, or when something changed, want the old editions
# as much as the new one.
_HISTORY = re.compile(
    r"\b(?:when did|when was|since when|used to|use to|previous(?:ly)?|prior|before|"
    r"originally|original|earlier|old(?:er)?|histor(?:y|ical)|chang(?:e|ed|es)|"
    r"went into effect|take effect|took effect|came into|adopted|introduced|edition|"
    r"version)\b",
    re.IGNORECASE,
)


def about_history(question: str) -> bool:
    return bool(_HISTORY.search(question) or _YEAR.search(question))
