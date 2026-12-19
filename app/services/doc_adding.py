"""Adding files to a document store from the Documents page (Add documents).

Someone who may upload picks one of the store's folders they can see, and the file goes
straight into that folder in the store, where the next sync reads it like any other.
The folder decides who sees it, exactly as if it had been put there by hand. A folder
filed by year (it has subfolders like 2025 and 2026) takes the file into the year
folder for the year in the file's name, or this year, making that folder if it's new.

Only folders that already hold a document the person can see are offered, so a folder
nobody shares, or one they can't see, is never a choice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import PurePosixPath

from app.ingest.extract import EXTENSIONS
from app.models import Document, User
from app.permissions import Role
from app.services.doc_folders import EMAIL
from app.stores import DocumentStore

YEAR = re.compile(r"(?<!\d)(19\d\d|20\d\d)(?!\d)")


class AddError(ValueError):
    """The file can't be added; the message is for the person adding it."""


@dataclass(frozen=True)
class Target:
    path: tuple[str, ...]  # the folder as the Documents page shows it
    store: DocumentStore
    folder: str  # the same folder in the store, e.g. "/HOA Portal/Board/Minutes"
    roles: list[str]  # who sees what's added here
    by_year: bool  # has year subfolders, so files go into one

    @property
    def label(self) -> str:
        return " / ".join(self.path) or self.store.name


def _parts(path: str) -> list[str]:
    return [p for p in path.split("/") if p]


def _may_add(user: User, roles: list[str] | None) -> bool:
    return roles is not None and (Role(user.role) == Role.ADMIN or user.role in roles)


def targets(
    user: User,
    documents: list[Document],
    stores: list[DocumentStore],
    where: dict[int, tuple[str, ...]],
) -> list[Target]:
    """The folders this person may add to, in the Documents page's order."""
    by_key = {st.key: st for st in stores if st.can_add}
    found: dict[tuple[str, ...], tuple[DocumentStore, str]] = {}
    for d in documents:
        store = by_key.get(d.source)
        if store is None or not d.source_path:
            continue
        shown = where[d.id]
        folder = _parts(str(PurePosixPath(d.source_path).parent))
        # The page's folders are the store's under its root, perhaps after a place name.
        tail = len(folder) - len(_parts(store.root))
        if tail < 0:
            continue
        lead = shown[: len(shown) - tail]
        base = folder[: len(folder) - tail]
        for k in range(tail + 1):
            found.setdefault(
                (*lead, *folder[len(base) : len(base) + k]),
                (store, "/" + "/".join(folder[: len(base) + k])),
            )
    # A store that starts with folders of its own (the portal's) offers them before they
    # hold anything, so its first file has somewhere to go.
    sources = {d.source for d in documents if d.source != EMAIL}
    for store in by_key.values():
        if not getattr(store, "empty_folders_offered", False):
            continue
        lead = (store.name,) if len(sources | {store.key}) > 1 else ()
        for prefix, _roles in store.folders:
            parts = _parts(prefix)
            folder = "/" + "/".join([*_parts(store.root), *parts])
            found.setdefault((*lead, *parts), (store, folder))
    out = []
    for path, (store, folder) in found.items():
        roles = store.roles_for(folder.lower() + "/file")
        if not _may_add(user, roles):
            continue
        years = any(
            len(p) == len(path) + 1 and p[: len(path)] == path and _is_year(p[-1]) for p in found
        )
        out.append(Target(path, store, folder, roles, years))
    return sorted(out, key=lambda t: [n.lower() for n in t.path])


def targets_for(db, user: User) -> list[Target]:
    """The folders this person may add to now, from the stores that take files."""
    from app.services import doc_folders
    from app.services import documents as doc_service
    from app.stores import stores

    found = [st for st in stores(db) if st.can_add]
    if not found:
        return []
    documents = doc_service.list_visible(db, user)
    return targets(user, documents, found, doc_folders.paths(documents, stores(db)))


def outline(found: list[Target]) -> list[tuple[Target, int, str]]:
    """The targets as a tree, for a folder menu: each with its depth under the nearest
    folder also on the menu, and its name relative to that folder."""
    out: list[tuple[Target, int, str]] = []
    depth: dict[tuple[str, ...], int] = {}
    for t in found:  # parents sort before their subfolders
        parent = next(
            (t.path[:k] for k in range(len(t.path) - 1, 0, -1) if t.path[:k] in depth), None
        )
        if parent is None:
            depth[t.path] = 0
            out.append((t, 0, t.label))
        else:
            depth[t.path] = depth[parent] + 1
            out.append((t, depth[t.path], " / ".join(t.path[len(parent) :])))
    return out


def _is_year(name: str) -> bool:
    return len(name) == 4 and name.isdigit()


def year_for(filename: str, today: date) -> str:
    """The year a file belongs to: the first year in its name, else this year."""
    m = YEAR.search(filename)
    return m.group(1) if m else str(today.year)


def clean_name(filename: str) -> str:
    """The file's own name, without any folder, if the portal can read its kind."""
    name = re.sub(r"[\x00-\x1f\x7f]", "", (filename or "").replace("\\", "/")).split("/")[-1]
    name = name.strip().rstrip(".").strip()
    if not name or name.startswith("."):
        raise AddError("The file needs a name.")
    if PurePosixPath(name).suffix.lower() not in EXTENSIONS:
        kinds = ", ".join(sorted(EXTENSIONS))
        raise AddError(f"{name}: the portal can only read {kinds} files.")
    return name[:200]


def destination(user: User, target: Target, filename: str, today: date) -> tuple[Target, str]:
    """Where the file goes (its year folder, if the target is filed by year) and its path
    in the store. The year folder's own audience is checked again: a deeper folder can be
    shared differently."""
    name = clean_name(filename)
    if not target.by_year:
        return target, f"{target.folder}/{name}"
    year = year_for(name, today)
    folder = f"{target.folder}/{year}"
    roles = target.store.roles_for(folder.lower() + "/file")
    if not _may_add(user, roles):
        raise AddError(f"You can't add files to {target.label} / {year}.")
    inner = Target((*target.path, year), target.store, folder, roles, False)
    return inner, f"{folder}/{name}"
