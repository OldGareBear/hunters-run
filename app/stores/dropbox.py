"""The Dropbox adapter: a store backed by a folder in a Dropbox account or team space."""

from __future__ import annotations

import json
from typing import Any

from app.config import Settings, base_settings, parse_folder_roles
from app.stores import register
from app.stores.base import DocumentStore, StoreFile


def _as_written(raw: str) -> list[tuple[str, list[str]]]:
    return [(str(name).strip("/"), sorted(set(roles))) for name, roles in json.loads(raw).items()]


@register
class DropboxStore(DocumentStore):
    kind = "dropbox"
    title = "Dropbox"
    # can_add: the Documents page may add files (the store's token needs files.content.write).
    CONFIG = frozenset({"root", "folder_roles", "namespace_id", "can_add"})
    # The app key and secret are the deployment's Dropbox app unless a store has its own.
    SECRETS = frozenset({"refresh_token", "app_key", "app_secret"})
    REQUIRED_SECRETS = frozenset({"refresh_token"})

    def __init__(self, *, client_args: dict[str, str] | None, **kw: Any) -> None:
        super().__init__(**kw)
        self._client_args = client_args  # None: the deployment's own client

    @classmethod
    def from_deployment(cls, s: Settings) -> DropboxStore:
        store = cls(
            key="dropbox",
            name="Dropbox",
            root=s.dropbox_root,
            folder_roles=s.dropbox_folder_map,
            client_args=None,
        )
        store.root_setting = "DROPBOX_ROOT"
        store.folders = _as_written(s.dropbox_folder_roles)
        store.can_add = s.dropbox_can_add
        return store

    @classmethod
    def from_record(
        cls, *, key: str, name: str, config: dict[str, Any], secrets: dict[str, str]
    ) -> DropboxStore:
        roles = config.get("folder_roles") or ""
        if not isinstance(roles, str):
            roles = json.dumps(roles)
        base = base_settings()
        store = cls(
            key=key,
            name=name,
            root=str(config.get("root") or "/"),
            folder_roles=parse_folder_roles(roles, what="folder_roles"),
            client_args={
                "app_key": secrets.get("app_key") or base.dropbox_app_key,
                "app_secret": secrets.get("app_secret") or base.dropbox_app_secret,
                "refresh_token": secrets.get("refresh_token", ""),
                "namespace_id": str(config.get("namespace_id") or ""),
            },
        )
        store.folders = _as_written(roles)
        store.can_add = config.get("can_add") in (True, "true", "True", "1", "yes")
        return store

    @classmethod
    def check_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        config = dict(config)
        if isinstance(config.get("folder_roles"), dict):
            config["folder_roles"] = json.dumps(config["folder_roles"])
        config = super().check_config(config)
        ns = str(config.get("namespace_id") or "").strip()
        if ns and not ns.isdigit():
            raise ValueError("namespace_id must be a number, e.g. 1234567890")
        return config

    def _client(self, for_request: bool = False):
        from app import dropbox as dbx

        if self._client_args is None:
            return dbx.get_dropbox(for_request)
        return dbx.client_for(for_request=for_request, **self._client_args)

    def list_files(self):
        return self._client().list_files(self.root)

    def download_with_meta(
        self, file_id: str, *, for_request: bool = False
    ) -> tuple[bytes, StoreFile]:
        return self._client(for_request).download_with_meta(file_id)

    def temporary_link_with_meta(self, file_id: str) -> tuple[str, StoreFile]:
        return self._client(for_request=True).temporary_link_with_meta(file_id)

    def add_file(self, path_display: str, data: bytes) -> StoreFile:
        if not self.can_add:
            return super().add_file(path_display, data)
        return self._client(for_request=True).add_file(path_display, data)
