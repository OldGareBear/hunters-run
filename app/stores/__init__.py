"""Document stores: where each community's board keeps its files.

A community can have any number of stores, each of any registered kind (Dropbox is the
first; add a kind by subclassing DocumentStore and decorating it with @register). Each
store has its own root folder, its own folder-to-group mapping and its own sealed
credentials, kept in the document_stores table. The first community may also use the
deployment's own Dropbox (DOCUMENT_SOURCE=dropbox and the DROPBOX_* settings), exactly
as before stores existed; its documents are filed under "dropbox".

The rest of the portal goes through stores(db) and store_for(db, key) and never names
an adapter.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.stores.base import DocumentStore, StoreError, StoreFile
from app.tenancy import DEFAULT_COMMUNITY_ID, current_community_id

__all__ = [
    "DocumentStore",
    "StoreError",
    "StoreFile",
    "build",
    "check",
    "kinds",
    "register",
    "store_for",
    "stores",
]

DEPLOYMENT_KEY = "dropbox"  # the deployment's own Dropbox, as filed before stores existed
_KINDS: dict[str, type[DocumentStore]] = {}


def register(cls: type[DocumentStore]) -> type[DocumentStore]:
    _KINDS[cls.kind] = cls
    return cls


def kinds() -> list[str]:
    return sorted(_KINDS)


def _kind(kind: str) -> type[DocumentStore]:
    try:
        return _KINDS[kind]
    except KeyError:
        raise ValueError(f"no store kind {kind!r}; use one of {', '.join(kinds())}") from None


def store_key(record_id: int) -> str:
    return f"store-{record_id}"


def secrets_context(record_id: int) -> str:
    return f"document_store:{record_id}"


def build(record) -> DocumentStore:
    """The store a document_stores row describes."""
    from app.security.secretbox import unseal

    cls = _kind(record.kind)
    return cls.from_record(
        key=store_key(record.id),
        name=record.name,
        config=dict(record.config or {}),
        secrets=unseal(record.secrets, secrets_context(record.id)),
    )


def check(kind: str, config: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
    """The config to store for a new or changed store, or ValueError. Changes nothing."""
    cls = _kind(kind)
    unknown = set(secrets) - cls.SECRETS
    if unknown:
        raise ValueError(f"{cls.title} stores don't take the secret {', '.join(sorted(unknown))}")
    return cls.check_config(config)


def deployment_store() -> DocumentStore | None:
    """The deployment's own Dropbox, for the first community, when it is configured."""
    s = get_settings()
    if current_community_id() not in (None, DEFAULT_COMMUNITY_ID):
        return None
    if s.document_source != "dropbox":
        return None
    return _kind("dropbox").from_deployment(s)


def stores(db: Session) -> list[DocumentStore]:
    """The current community's enabled stores, the deployment's Dropbox first."""
    from app.models import DocumentStoreRecord

    found = [st for st in [deployment_store()] if st]
    rows = db.scalars(
        select(DocumentStoreRecord)
        .where(DocumentStoreRecord.enabled.is_(True))
        .order_by(DocumentStoreRecord.id)
    )
    return found + [build(r) for r in rows]


def store_for(db: Session, key: str) -> DocumentStore | None:
    return next((st for st in stores(db) if st.key == key), None)


def parse_value(raw: str) -> Any:
    """A KEY=VALUE value from the command line: JSON if it parses as an object, else text."""
    text = raw.strip()
    if text.startswith("{"):
        return json.loads(text)
    return raw


from app.stores import dropbox as _dropbox  # noqa: E402,F401 - registers the Dropbox kind
from app.stores import portal as _portal  # noqa: E402,F401 - registers the portal's own kind
