"""Editions: when a document has been replaced by a newer version of itself.

Associations keep old copies on purpose ("Handbook, 2020" beside "Handbook 2026"), and the
history is worth having: "when did this rule start?" But day to day, Hunter should answer
from the newest one. Nothing has to be marked by hand: two documents are editions of one
another when their titles match once years and words like "revised" or "copy" are taken
out, and they're in the same kind of document (the taxonomy). The one with the latest
year is the current edition. Without a year in the title, the folder path or the
document's own date, a document isn't treated as an edition of anything.

Series that are meant to pile up (minutes, statements, letters, applications) are never
editions of each other, even when their titles match.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Document, DocumentAccess, User, as_utc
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
    """The year of this edition: the latest year in its title or file name, else in its
    folder path, else its own date."""
    for text in (f"{doc.title} {doc.filename}", doc.source_path or ""):
        years = [int(y) for y in _YEAR.findall(text)]
        if years:
            return max(years)
    return doc.doc_date.year if doc.doc_date else None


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
    q = select(Document).where(Document.status == "ready", Document.deleted_at.is_(None))
    roles = visible_roles_for(user) if user is not None else None
    if roles is not None:
        q = q.where(
            select(1)
            .where(DocumentAccess.document_id == Document.id, DocumentAccess.role.in_(roles))
            .exists()
        )
    families: dict[tuple[str, str], list[tuple[int, Document]]] = {}
    for doc in db.scalars(q):
        category = doc.primary_category
        if _is_series(category, doc.title):
            continue
        key = family_key(doc.title)
        year = edition_year(doc)
        if not key or year is None:
            continue
        families.setdefault((category.split(".", 1)[0], key), []).append((year, doc))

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
