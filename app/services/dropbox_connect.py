"""An HOA connects its own Dropbox, from the Setup page.

The administrator presses Connect Dropbox and approves the deployment's Dropbox app in
Dropbox. Dropbox sends them back with a code, which the portal turns into a token for
their account and keeps sealed, like any store's. Nothing is read yet: they then pick the
folder the portal reads and, for each folder in it, who sees what's inside (the board and
management, or everyone). Only then is the store turned on and read.

Dropbox only returns people to addresses registered with the app, so with WEB_DOMAIN set
every HOA comes back through one address on the platform's own host
(https://WEB_DOMAIN/dropbox/callback), which forwards them to the BASE_URL of the HOA
named in the signed state. The HOA's page checks that the same person, in the same
browser, started it, within ten minutes.
"""

from __future__ import annotations

import json
import secrets
from urllib.parse import urlencode

import httpx
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import base_settings
from app.models import DocumentStoreRecord, User

AUTHORIZE_URL = "https://www.dropbox.com/oauth2/authorize"
STATE_MAX_AGE = 600
NONCE_COOKIE = "hoa_dropbox"
SCOPES = "account_info.read files.metadata.read files.content.read files.content.write"
# Who sees a folder's files, as the folder picker offers it.
AUDIENCES = {
    "board": ["board", "management"],
    "everyone": ["board", "homeowner", "management"],
}
PENDING = "{}"  # a connection whose folders aren't chosen yet
FINISH = "/setup/dropbox/finish"


class ConnectError(Exception):
    """Connecting didn't work; the message is for the administrator."""


def available() -> bool:
    s = base_settings()
    return bool(s.dropbox_connect and s.dropbox_app_key and s.dropbox_app_secret)


def redirect_uri(base_url: str) -> str:
    """Where Dropbox sends people back: one address for every HOA where there's a domain."""
    from app.platform import domain

    d = domain()
    if d:
        return f"https://{d}/dropbox/callback"
    return base_url.rstrip("/") + FINISH


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(base_settings().secret_key, salt="dropbox-connect")


def start(user: User, community_id: int, base_url: str) -> tuple[str, str]:
    """The Dropbox address to send the administrator to, and the nonce for their cookie."""
    nonce = secrets.token_urlsafe(24)
    state = _signer().dumps({"c": community_id, "u": user.id, "n": nonce})
    query = urlencode(
        {
            "client_id": base_settings().dropbox_app_key,
            "response_type": "code",
            "token_access_type": "offline",
            "redirect_uri": redirect_uri(base_url),
            "scope": SCOPES,
            "state": state,
        }
    )
    return f"{AUTHORIZE_URL}?{query}", nonce


def read_state(state: str) -> dict:
    try:
        data = _signer().loads(state, max_age=STATE_MAX_AGE)
    except BadSignature:
        raise ConnectError("That link has expired. Press Connect Dropbox again.") from None
    if not isinstance(data, dict) or not {"c", "u", "n"} <= set(data):
        raise ConnectError("That link has expired. Press Connect Dropbox again.")
    return data


def forward_to(state: str) -> str:
    """The HOA page a returning administrator goes on to (the platform's callback)."""
    from app.communities import settings_for

    return settings_for(int(read_state(state)["c"])).base_url.rstrip("/") + FINISH


def exchange(code: str, base_url: str) -> str:
    """The refresh token for the code Dropbox gave."""
    from app.dropbox import TOKEN_URL

    s = base_settings()
    try:
        resp = httpx.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri(base_url),
            },
            auth=(s.dropbox_app_key, s.dropbox_app_secret),
            timeout=15,
        )
    except httpx.HTTPError:
        raise ConnectError("Dropbox couldn't be reached. Try again in a minute.") from None
    if resp.status_code != 200 or "refresh_token" not in resp.text:
        raise ConnectError("Dropbox didn't accept the connection. Press Connect Dropbox again.")
    return resp.json()["refresh_token"]


def account(refresh_token: str) -> tuple[str, str]:
    """The connected account's name, and the namespace to read: a team's whole space
    (its team folders) where the account belongs to a team, otherwise its own."""
    from app.dropbox import API, client_for

    s = base_settings()
    client = client_for(
        app_key=s.dropbox_app_key,
        app_secret=s.dropbox_app_secret,
        refresh_token=refresh_token,
        namespace_id="",
        for_request=True,
    )
    resp = client._call(f"{API}/users/get_current_account", json_body=None)
    if resp.status_code != 200:
        raise ConnectError("Dropbox didn't say whose account it is. Try again.")
    body = resp.json()
    name = str((body.get("name") or {}).get("display_name") or "")[:150]
    root = body.get("root_info") or {}
    ns = str(root.get("root_namespace_id") or "")
    home = str(root.get("home_namespace_id") or "")
    return name, ns if ns and ns != home else ""


def connect(db: Session, user: User, refresh_token: str, name: str, namespace_id: str):
    """Keep the connection, turned off until its folders are chosen."""
    from app import stores
    from app.security.secretbox import seal

    record = DocumentStoreRecord(
        kind="dropbox",
        name=f"Dropbox ({name})" if name else "Dropbox",
        config={"root": "/", "folder_roles": PENDING, "namespace_id": namespace_id},
        secrets="",
        enabled=False,
    )
    db.add(record)
    db.flush()
    record.secrets = seal({"refresh_token": refresh_token}, stores.secrets_context(record.id))
    db.flush()
    return record


def pending(db: Session) -> DocumentStoreRecord | None:
    """The newest Dropbox connection, on or not, made from the Setup page."""
    return db.scalar(
        select(DocumentStoreRecord)
        .where(DocumentStoreRecord.kind == "dropbox")
        .order_by(DocumentStoreRecord.id.desc())
    )


def _client(record: DocumentStoreRecord):
    from app import stores
    from app.dropbox import client_for
    from app.security.secretbox import unseal

    s = base_settings()
    found = unseal(record.secrets, stores.secrets_context(record.id))
    return client_for(
        app_key=s.dropbox_app_key,
        app_secret=s.dropbox_app_secret,
        refresh_token=found.get("refresh_token", ""),
        namespace_id=str((record.config or {}).get("namespace_id") or ""),
        for_request=True,
    )


def clean_path(path: str) -> str:
    parts = [p for p in (path or "").split("/") if p and p not in (".", "..")]
    return "/" + "/".join(parts)


def folders(record: DocumentStoreRecord, path: str) -> list[str]:
    """The folders directly in `path` of the connected Dropbox, by name."""
    return sorted(_client(record).list_folders(clean_path(path)), key=str.lower)


def choose(
    db: Session, record: DocumentStoreRecord, root: str, audiences: dict[str, str], can_add: bool
) -> None:
    """Read `root`, sharing each named subfolder with its audience, and turn the store on."""
    from app import stores

    shared = {name: AUDIENCES[aud] for name, aud in audiences.items() if aud in AUDIENCES and name}
    if not shared:
        raise ConnectError("Share at least one folder, with the board or with everyone.")
    config = {
        "root": clean_path(root),
        "folder_roles": json.dumps(shared),
        "namespace_id": str((record.config or {}).get("namespace_id") or ""),
        "can_add": "true" if can_add else "false",
    }
    try:
        record.config = stores.check("dropbox", config, {})
    except ValueError as exc:
        raise ConnectError(str(exc)) from None
    record.enabled = True
    db.flush()
    stores.build(record)
