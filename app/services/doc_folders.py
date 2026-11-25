"""The Documents page's folders: the store's own folders, built from what the viewer can see.

A document from a store (the Dropbox sync) sits in the folder its file is in, under the
store's root. Uploaded documents sit at the top. Board email threads and their
attachments sit in a "Board email" folder, by year. When documents come from more than one
place, each place is a top-level folder of its own. Only documents the viewer may see are
ever passed in, so a folder that holds nothing of theirs never shows.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from itertools import groupby
from pathlib import PurePosixPath

from app.models import Document, as_utc
from app.stores import DocumentStore

UPLOADED = "Uploaded to the portal"
EMAIL, EMAIL_FOLDER = "email", "Board email"  # app/services/email_index.py

Path = tuple[str, ...]


@dataclass(frozen=True)
class Folder:
    name: str
    path: str  # for the link: names joined with "/"
    count: int  # documents in it and its subfolders


def _parts(path: str) -> list[str]:
    return [p for p in path.split("/") if p]


def folder_of(doc: Document, roots: dict[str, str], places: dict[str, str] | None) -> Path:
    """The folder a document shows in. places maps each source to its top-level name, or is
    None when every document comes from one place."""
    parts: list[str] = []
    if doc.source != "upload" and doc.source_path:
        parts = _parts(str(PurePosixPath(doc.source_path).parent))
        root = _parts(roots.get(doc.source, "/"))
        if [p.lower() for p in parts[: len(root)]] == [p.lower() for p in root]:
            parts = parts[len(root) :]
    if places:
        parts = [places[doc.source], *parts]
    return tuple(parts)


def paths(documents: list[Document], stores: list[DocumentStore]) -> dict[int, Path]:
    """Each document's folder, by id. Board email always sits in a top-level folder of its
    own, by year, and doesn't count as a place of its own for the rest."""
    roots = {st.key: st.root for st in stores}
    names = {st.key: st.name for st in stores}
    sources = sorted(
        {d.source for d in documents if d.source != EMAIL}, key=lambda s: (s == "upload", s)
    )
    places = None
    if len(sources) > 1:
        places = {s: UPLOADED if s == "upload" else names.get(s, s) for s in sources}
    out = {}
    for d in documents:
        if d.source == EMAIL:
            year = d.source_path.strip("/").split("/")[0] if d.source_path else ""
            out[d.id] = (EMAIL_FOLDER, year) if year else (EMAIL_FOLDER,)
        else:
            out[d.id] = folder_of(d, roots, places)
    return out


def parse(folder: str) -> Path:
    return tuple(_parts(folder))


def browse(documents: list[Document], where: dict[int, Path], here: Path):
    """The subfolders of `here` with their counts, and the documents right in it."""
    n = len(here)
    under = Counter(
        where[d.id][n] for d in documents if where[d.id][:n] == here and len(where[d.id]) > n
    )
    folders = [
        Folder(name, "/".join((*here, name)), count)
        for name, count in sorted(under.items(), key=lambda kv: _folder_order(kv[0]))
    ]
    return folders, [d for d in documents if where[d.id] == here]


def _folder_order(name: str):
    # Year folders newest first, ahead of the rest; the rest by name.
    if name.isdigit() and len(name) == 4:
        return (0, -int(name), "")
    return (1, 0, name.lower())


def exists(where: dict[int, Path], here: Path) -> bool:
    return not here or any(p[: len(here)] == here for p in where.values())


def crumbs(here: Path) -> list[tuple[str, str]]:
    """(name, path) for each folder from the top down to `here`."""
    return [(name, "/".join(here[: i + 1])) for i, name in enumerate(here)]


def when(doc: Document) -> date:
    """The date a document is filed under: the one it's about, else when it was added."""
    return doc.doc_date or as_utc(doc.created_at).date()


def by_year(documents: list[Document]) -> list[tuple[int, list[Document]]]:
    """Newest year first; newest document first within a year, then by title."""
    ordered = sorted(documents, key=lambda d: (-when(d).toordinal(), d.title.lower()))
    return [(year, list(group)) for year, group in groupby(ordered, key=lambda d: when(d).year)]
