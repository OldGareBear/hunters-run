"""A small Dropbox API client.

The portal lists and downloads files, and, only where DROPBOX_CAN_ADD is on, adds new
ones (the Documents page's Add documents). It never replaces, moves or deletes anything
in Dropbox: a new file whose name is taken gets a numbered name instead. Give the
Dropbox app the files.metadata.read and files.content.read scopes, plus
files.content.write for adding (DEPLOY.md, step 13), and nothing else.

Authentication uses a long-lived refresh token (get one with
`python -m app.cli dropbox-auth`); short-lived access tokens are fetched and
refreshed automatically.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache

import httpx

from app.config import get_settings
from app.stores.base import StoreError, StoreFile

TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"  # noqa: S105 - endpoint, not a secret
API = "https://api.dropboxapi.com/2"
CONTENT = "https://content.dropboxapi.com/2"


class DropboxError(StoreError):
    pass


@dataclass(frozen=True)
class DropboxFile(StoreFile):
    @classmethod
    def from_api(cls, e: dict) -> DropboxFile:
        return cls(
            id=e["id"],
            name=e["name"],
            path_lower=e["path_lower"],
            path_display=e.get("path_display", e["path_lower"]),
            content_hash=e.get("content_hash", e.get("rev", "")),
            size=int(e.get("size", 0)),
        )


# A web request has to answer inside API Gateway's 29 seconds, so calls made while
# serving a page get short timeouts, one retry and short waits. Background work
# (the sync) keeps the defaults.
REQUEST_LIMITS = {"timeout": httpx.Timeout(8.0, connect=3.0), "max_retries": 1, "max_wait": 2.0}


class DropboxClient:
    def __init__(
        self,
        *,
        app_key: str,
        app_secret: str,
        refresh_token: str,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 3,
        timeout: float | httpx.Timeout = 60,
        max_wait: float = 60,
        namespace_id: str = "",
    ) -> None:
        self._creds = (app_key, app_secret, refresh_token)
        # Paths are read inside this namespace (a team space or team folder) when set.
        self._path_root = (
            json.dumps({".tag": "namespace_id", "namespace_id": namespace_id.strip()})
            if namespace_id.strip()
            else None
        )
        self._http = httpx.Client(timeout=timeout, transport=transport)
        self._token: str | None = None
        self._token_expires = 0.0
        self._lock = threading.Lock()
        self._max_retries = max_retries
        self._max_wait = max_wait  # longest pause before a retry, whatever Retry-After says

    def _access_token(self, force: bool = False) -> str:
        with self._lock:
            if force or not self._token or time.monotonic() > self._token_expires - 60:
                app_key, app_secret, refresh_token = self._creds
                resp = self._http.post(
                    TOKEN_URL,
                    data={"grant_type": "refresh_token", "refresh_token": refresh_token},
                    auth=(app_key, app_secret),
                )
                if resp.status_code != 200:
                    raise DropboxError(f"Dropbox sign-in failed ({resp.status_code})")
                body = resp.json()
                self._token = body["access_token"]
                self._token_expires = time.monotonic() + float(body.get("expires_in", 14400))
            return self._token

    def _call(
        self,
        url: str,
        *,
        arg: dict | None = None,
        json_body: dict | None = None,
        content: bytes | None = None,
        resend: bool = True,
    ) -> httpx.Response:
        """resend=False: don't send again after a dropped connection or a server error,
        which may have happened after Dropbox did the work (an upload would be added twice).
        Refusals Dropbox makes before doing anything (an expired token, 429) are retried."""
        refreshed = False
        resp: httpx.Response | None = None
        for attempt in range(self._max_retries + 1):
            headers = {"Authorization": f"Bearer {self._access_token()}"}
            if self._path_root:
                headers["Dropbox-API-Path-Root"] = self._path_root
            if arg is not None:
                headers["Dropbox-API-Arg"] = json.dumps(arg)  # ASCII-escaped, as required
            try:
                if content is not None:
                    headers["Content-Type"] = "application/octet-stream"
                    resp = self._http.post(url, headers=headers, content=content)
                else:
                    resp = self._http.post(url, headers=headers, json=json_body)
            except httpx.TransportError as exc:
                if attempt == self._max_retries or not resend:
                    raise DropboxError("Dropbox is unreachable") from exc
                time.sleep(min(2**attempt, self._max_wait))
                continue
            if resp.status_code == 401 and not refreshed:
                refreshed = True
                self._access_token(force=True)
                continue
            if resp.status_code == 429 or (resp.status_code >= 500 and resend):
                if attempt < self._max_retries:
                    wait = float(resp.headers.get("Retry-After", 2**attempt))
                    time.sleep(min(wait, self._max_wait))
                    continue
            return resp
        assert resp is not None  # noqa: S101 - loop always runs at least once
        return resp

    @staticmethod
    def _error(resp: httpx.Response, what: str) -> DropboxError:
        summary = ""
        try:
            summary = resp.json().get("error_summary", "")
        except ValueError:
            pass
        if resp.status_code == 409 and "not_found" in summary:
            return DropboxError(f"{what}: not found in Dropbox")
        if resp.status_code in (400, 401) and "files.content.write" in resp.text:
            return DropboxError(
                f"{what}: the portal's Dropbox connection can only read. An admin can let it "
                "add files (DEPLOY.md, step 13)."
            )
        if resp.status_code == 422:  # the path root (DROPBOX_NAMESPACE_ID) was refused
            return DropboxError(
                f"{what}: Dropbox refused DROPBOX_NAMESPACE_ID ({summary or 'invalid root'}). "
                "Check it's a namespace the connected account can read."
            )
        return DropboxError(f"{what} failed ({resp.status_code} {summary})".strip())

    def list_files(self, root: str) -> Iterator[DropboxFile]:
        """Every file under `root`, recursively (folders themselves are skipped)."""
        path = "/" + root.strip("/") if root.strip("/") else ""
        resp = self._call(
            f"{API}/files/list_folder",
            json_body={"path": path, "recursive": True, "include_deleted": False, "limit": 2000},
        )
        while True:
            if resp.status_code != 200:
                raise self._error(resp, f"Listing {path or '/'}")
            body = resp.json()
            for e in body.get("entries", []):
                if e.get(".tag") == "file":
                    yield DropboxFile.from_api(e)
            if not body.get("has_more"):
                return
            resp = self._call(
                f"{API}/files/list_folder/continue", json_body={"cursor": body["cursor"]}
            )

    def list_folders(self, path: str) -> list[str]:
        """The names of the folders directly in `path` (not recursive)."""
        path = "/" + path.strip("/") if path.strip("/") else ""
        resp = self._call(
            f"{API}/files/list_folder",
            json_body={"path": path, "recursive": False, "include_deleted": False, "limit": 2000},
        )
        names: list[str] = []
        while True:
            if resp.status_code != 200:
                raise self._error(resp, f"Listing {path or '/'}")
            body = resp.json()
            names += [e["name"] for e in body.get("entries", []) if e.get(".tag") == "folder"]
            if not body.get("has_more"):
                return names
            resp = self._call(
                f"{API}/files/list_folder/continue", json_body={"cursor": body["cursor"]}
            )

    def temporary_link(self, file_id: str) -> str:
        """A direct download link for the file that works for 4 hours."""
        return self.temporary_link_with_meta(file_id)[0]

    def temporary_link_with_meta(self, file_id: str) -> tuple[str, DropboxFile]:
        """The link, and the file as it is now (where it lives, its size)."""
        resp = self._call(f"{API}/files/get_temporary_link", json_body={"path": file_id})
        if resp.status_code != 200:
            raise self._error(resp, "Download link")
        body = resp.json()
        try:
            return body["link"], DropboxFile.from_api(body["metadata"])
        except (KeyError, TypeError) as exc:
            raise DropboxError("Download link: Dropbox didn't describe the file") from exc

    def download(self, file_id: str) -> bytes:
        return self.download_with_meta(file_id)[0]

    def download_with_meta(self, file_id: str) -> tuple[bytes, DropboxFile]:
        """The file's bytes, and the file as it is now, from the Dropbox-API-Result header."""
        resp = self._call(f"{CONTENT}/files/download", arg={"path": file_id})
        if resp.status_code != 200:
            raise self._error(resp, "Download")
        try:
            meta = DropboxFile.from_api(json.loads(resp.headers["Dropbox-API-Result"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise DropboxError("Download: Dropbox didn't describe the file") from exc
        return resp.content, meta

    def add_file(self, path: str, data: bytes) -> DropboxFile:
        """Add a new file at `path` (its folders are made as needed). Never replaces one:
        if the name is taken, Dropbox picks a numbered name, e.g. "Minutes (1).pdf"."""
        resp = self._call(
            f"{CONTENT}/files/upload",
            arg={"path": path, "mode": "add", "autorename": True, "mute": False},
            content=data,
            resend=False,
        )
        if resp.status_code != 200:
            raise self._error(resp, "Adding the file")
        try:
            body = resp.json()
            return DropboxFile.from_api({".tag": "file", **body})
        except (KeyError, TypeError, ValueError) as exc:
            raise DropboxError("Adding the file: Dropbox didn't describe it") from exc


def get_dropbox(for_request: bool = False) -> DropboxClient:
    """The deployment's own Dropbox client (DROPBOX_* settings), for background work or,
    with `for_request`, for web requests. It belongs to the first community only."""
    from app.tenancy import DEFAULT_COMMUNITY_ID, current_community_id

    if current_community_id() not in (None, DEFAULT_COMMUNITY_ID):
        raise DropboxError("The deployment's Dropbox belongs to the first community only")
    s = get_settings()
    return client_for(
        app_key=s.dropbox_app_key,
        app_secret=s.dropbox_app_secret,
        refresh_token=s.dropbox_refresh_token,
        namespace_id=s.dropbox_namespace_id,
        for_request=for_request,
    )


@lru_cache(maxsize=64)
def client_for(
    *, app_key: str, app_secret: str, refresh_token: str, namespace_id: str, for_request: bool
) -> DropboxClient:
    """One client per set of credentials, so each store keeps its own token."""
    if not (app_key and app_secret and refresh_token):
        raise DropboxError("Dropbox isn't connected (set DROPBOX_APP_KEY, _SECRET, _REFRESH_TOKEN)")
    return DropboxClient(
        app_key=app_key,
        app_secret=app_secret,
        refresh_token=refresh_token,
        namespace_id=namespace_id,
        **(REQUEST_LIMITS if for_request else {}),
    )


get_dropbox.cache_clear = client_for.cache_clear  # type: ignore[attr-defined]
