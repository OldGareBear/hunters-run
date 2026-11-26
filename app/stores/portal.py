"""The portal's own store: an HOA that has nowhere to keep its documents keeps them with us.

Files are kept in the deployment's encrypted storage (app/storage: S3 with a KMS key in
production, encrypted files on disk in development), and listed in stored_files. It
works like any other store: people add files from the Documents page into one of its
folders, the sync reads them, and the folder decides who sees them. It starts with three
folders (DEFAULT_FOLDERS): Board, Homeowners and Archive.

As with Dropbox, the portal never replaces or deletes a file here: adding a file whose
name is taken keeps both, the new one numbered, e.g. "Minutes (1).pdf".
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import select

from app.config import get_settings, parse_folder_roles
from app.stores import register
from app.stores.base import DocumentStore, StoreError, StoreFile

KIND = "portal"
# Who sees each starting folder. Administrators see everything anyway.
DEFAULT_FOLDERS = {
    "Board": ["board", "management"],
    "Homeowners": ["board", "homeowner", "management"],
    "Archive": ["board", "management"],
}
LINK_SECONDS = 300


def storage_ready() -> bool:
    """Whether files can be kept here: S3 with a key, or (off production) local disk."""
    s = get_settings()
    if s.storage_backend == "s3":
        return bool(s.s3_bucket and s.s3_kms_key_id)
    return not s.is_production or bool(s.storage_encryption_key)


def _file(row) -> StoreFile:
    return StoreFile(
        id=str(row.id),
        name=PurePosixPath(row.path_display).name,
        path_lower=row.path_lower,
        path_display=row.path_display,
        content_hash=row.content_hash,
        size=row.size,
    )


def _numbered(path: str, n: int) -> str:
    p = PurePosixPath(path)
    return str(p.with_name(f"{p.stem} ({n}){p.suffix}"))


@register
class PortalStore(DocumentStore):
    kind = KIND
    title = "Stored with us"
    CONFIG = frozenset({"folder_roles"})

    def __init__(self, *, record_id: int, **kw: Any) -> None:
        super().__init__(**kw)
        self.record_id = record_id
        self.root_setting = "the store's folders"
        self.can_add = True
        self.empty_folders_offered = True  # Add documents offers its folders before any file

    @classmethod
    def from_record(
        cls, *, key: str, name: str, config: dict[str, Any], secrets: dict[str, str]
    ) -> PortalStore:
        roles = config.get("folder_roles") or json.dumps(DEFAULT_FOLDERS)
        if not isinstance(roles, str):
            roles = json.dumps(roles)
        store = cls(
            record_id=int(key.rsplit("-", 1)[1]),
            key=key,
            name=name,
            root="/",
            folder_roles=parse_folder_roles(roles, what="folder_roles"),
        )
        store.folders = [(str(n).strip("/"), sorted(set(r))) for n, r in json.loads(roles).items()]
        return store

    @classmethod
    def check_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        config = dict(config)
        if isinstance(config.get("folder_roles"), dict):
            config["folder_roles"] = json.dumps(config["folder_roles"])
        config.setdefault("folder_roles", json.dumps(DEFAULT_FOLDERS))
        return super().check_config(config)

    # The store opens its own session: stores are built without one. The community is
    # the current one (app/tenancy), as for every read.
    def _session(self):
        from app.db import session_factory

        return session_factory()()

    def _rows(self, db):
        from app.models import StoredFile

        return select(StoredFile).where(StoredFile.store_id == self.record_id)

    def list_files(self):
        with self._session() as db:
            return [_file(r) for r in db.scalars(self._rows(db))]

    def _row(self, db, file_id: str):
        from app.models import StoredFile

        row = db.scalar(self._rows(db).where(StoredFile.id == int(file_id)))
        if row is None:
            raise StoreError("That file isn't stored here any more")
        return row

    def download_with_meta(
        self, file_id: str, *, for_request: bool = False
    ) -> tuple[bytes, StoreFile]:
        from app.storage import StorageError, get_storage

        if not file_id.isdigit():
            raise StoreError("No such file")
        with self._session() as db:
            row = self._row(db, file_id)
            try:
                return get_storage().get(row.storage_key), _file(row)
            except StorageError as exc:
                raise StoreError(str(exc)) from exc

    def temporary_link_with_meta(self, file_id: str) -> tuple[str, StoreFile]:
        from app.storage import StorageError, get_storage

        if not file_id.isdigit():
            raise StoreError("No such file")
        with self._session() as db:
            row = self._row(db, file_id)
            try:
                return get_storage().link(row.storage_key, LINK_SECONDS), _file(row)
            except StorageError as exc:
                raise StoreError(str(exc)) from exc

    def add_file(self, path_display: str, data: bytes) -> StoreFile:
        from app.models import StoredFile
        from app.storage import StorageError, get_storage
        from app.tenancy import require_community

        path_display = "/" + "/".join(p for p in path_display.split("/") if p)
        with self._session() as db:
            taken = {
                r.lower()
                for r in db.scalars(
                    select(StoredFile.path_lower).where(StoredFile.store_id == self.record_id)
                )
            }
            path, n = path_display, 0
            while path.lower() in taken:
                n += 1
                path = _numbered(path_display, n)
            key = f"stores/{require_community()}/{self.record_id}/{uuid.uuid4().hex}"
            try:
                get_storage().put(key, data, "application/octet-stream")
            except StorageError as exc:
                raise StoreError(f"Couldn't keep {PurePosixPath(path).name}: {exc}") from exc
            row = StoredFile(
                store_id=self.record_id,
                path_display=path[:1000],
                path_lower=path.lower()[:1000],
                size=len(data),
                content_hash=hashlib.sha256(data).hexdigest(),
                storage_key=key,
            )
            db.add(row)
            db.commit()
            return _file(row)
