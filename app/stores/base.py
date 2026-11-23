"""What every document store is: a place a board keeps its files.

A store lists files, gives back a file's bytes (or a short-lived link to them) and says
where the file is now. A store that allows it (can_add) also takes new files; nothing in a
store is ever replaced, moved or deleted by the portal. The folder a file sits in decides
who may see it (folder_roles). Adapters (Dropbox, and later others) implement the three
reads; the sync and the download pages only ever talk to this interface.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, ClassVar


class StoreError(Exception):
    """A store couldn't be reached or refused a read. Passing; the next try may work."""


@dataclass(frozen=True)
class StoreFile:
    id: str  # stable across renames and moves
    name: str
    path_lower: str
    path_display: str
    content_hash: str
    size: int


def _parts(path: str) -> list[str]:
    return [p for p in path.lower().split("/") if p]


class DocumentStore(ABC):
    """One configured store. `key` is what its documents and sync state are filed under."""

    kind: ClassVar[str]  # registry name, e.g. "dropbox"
    title: ClassVar[str]  # shown to people, e.g. "Dropbox"
    # Settings a record of this kind takes: plain ones in config, secret ones sealed.
    CONFIG: ClassVar[frozenset[str]] = frozenset()
    SECRETS: ClassVar[frozenset[str]] = frozenset()
    REQUIRED_SECRETS: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self, *, key: str, name: str, root: str, folder_roles: list[tuple[str, list[str]]]
    ) -> None:
        self.key = key
        self.name = name or self.title
        self.root = "/" + "/".join(p for p in root.split("/") if p)
        self.folder_roles = folder_roles  # deepest first, as parse_folder_roles returns
        # For people: each shared folder as written, with who can see it.
        self.folders = [(prefix, roles) for prefix, roles in folder_roles]
        self.root_setting = "the store's root folder"
        self.can_add = False  # takes new files from the Documents page (add_file)

    def roles_for(self, path_lower: str) -> list[str] | None:
        """Groups who may see a file at this path, or None if it isn't in a shared folder."""
        root, parts = _parts(self.root), _parts(path_lower)
        if parts[: len(root)] != root:
            return None
        folder = "/".join(parts[len(root) : -1])  # the containing folder, under the root
        for prefix, roles in self.folder_roles:
            if folder == prefix or folder.startswith(prefix + "/"):
                return roles
        return None

    @classmethod
    def check_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        """The config as it will be stored, or ValueError. Adapters add their own checks."""
        from app.config import parse_folder_roles

        unknown = set(config) - cls.CONFIG
        if unknown:
            raise ValueError(
                f"{cls.title} stores don't take {', '.join(sorted(unknown))}; "
                f"use {', '.join(sorted(cls.CONFIG))}"
            )
        parse_folder_roles(config.get("folder_roles") or "", what="folder_roles")
        return config

    @abstractmethod
    def list_files(self) -> Iterable[StoreFile]:
        """Every file under the root, recursively."""

    @abstractmethod
    def download_with_meta(
        self, file_id: str, *, for_request: bool = False
    ) -> tuple[bytes, StoreFile]:
        """The file's bytes and where it is now. for_request: a web request is waiting."""

    @abstractmethod
    def temporary_link_with_meta(self, file_id: str) -> tuple[str, StoreFile]:
        """A short-lived download link for a file too big to pass through, and where it is."""

    def add_file(self, path_display: str, data: bytes) -> StoreFile:
        """Add a new file at this path, never replacing one; only when can_add."""
        raise StoreError(f"{self.name} doesn't take new files from the portal")
