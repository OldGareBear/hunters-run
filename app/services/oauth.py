"""Sign-in for apps: OAuth 2.1 with PKCE, so an app like Claude can ask a person for
read access to the portal and the person approves it on a consent page.

The flow, as the MCP authorization spec has it:

1. The app reads where to sign in from this community's metadata (app/routes/oauth.py).
2. It registers itself (dynamic client registration, RFC 7591). Registering grants
   nothing; it only names the app and the addresses it may be sent back to.
3. The person signs in on the website as usual, and approves the app. That makes a grant
   and a one-time code, which goes back to the app's own address.
4. The app trades the code, and the PKCE verifier only it knows, for a short-lived access
   token and a refresh token. Each refresh token works once and hands back a new pair; a
   refresh token used twice means it was copied, so the whole grant is ended.

Everything is scoped to one community (the tables are community-owned), so an app
approved at one community's address can do nothing at another's. Tokens carry no
permissions of their own: the app may read what the person's role lets them read today.
Only hashes of codes, tokens and secrets are stored.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import OAuthClient, OAuthCode, OAuthGrant, OAuthToken, User, as_utc
from app.security.tokens import hash_token, new_token, tokens_equal

ACCESS_PREFIX = "hoa_oat_"
REFRESH_PREFIX = "hoa_ort_"
ACCESS_LIFETIME = timedelta(hours=1)
REFRESH_LIFETIME = timedelta(days=30)
CODE_LIFETIME = timedelta(minutes=5)
TOUCH_EVERY = timedelta(minutes=5)

READ = "read"
WRITE = "write"  # changes, each one a tool the person may already use on the website
SCOPES = (READ, WRITE)  # what a grant may be for; writes need their own tick on consent
OFFLINE = "offline_access"  # asked for by apps that want a refresh token; always given
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
MAX_REDIRECT_URIS = 5
UNUSED_CLIENT_DAYS = 1  # a registration nobody approved is cleared after this
# A redirect address's host: a DNS name, or a loopback address. Nothing else, since the
# consent page puts its origin in its Content-Security-Policy.
HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*|::1")


class OAuthError(Exception):
    """An OAuth error answer: `error` is the RFC's code, `description` plain words."""

    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


class BadAuthorizeRequest(OAuthError):
    """A request that can't be sent back to the app (no such app, or an address it
    didn't register), so the person is shown the problem instead."""


class SendBack(OAuthError):
    """A request to approve an app that's wrong in a way the app should hear about: the
    error goes back to the app's own (checked) address."""

    def __init__(self, error: str, description: str, redirect_uri: str, state: str):
        super().__init__(error, description)
        self.redirect_uri = redirect_uri
        self.state = state


# --- Registering an app ----------------------------------------------------------------


def _loopback(uri: str) -> bool:
    parts = urlsplit(uri)
    return parts.scheme == "http" and (parts.hostname or "") in ("localhost", "127.0.0.1", "::1")


def _check_redirect_uri(uri: object) -> str:
    if not isinstance(uri, str) or not uri or len(uri) > 500:
        raise OAuthError("invalid_redirect_uri", "Each redirect URI must be a short address.")
    parts = urlsplit(uri)
    if parts.fragment or not parts.netloc:
        raise OAuthError("invalid_redirect_uri", f"{uri} isn't a full address without a #.")
    try:
        parts.port  # noqa: B018  (raises on a port that isn't a number)
    except ValueError:
        raise OAuthError("invalid_redirect_uri", f"{uri} has a port that isn't valid.") from None
    if "@" in parts.netloc or not HOSTNAME.fullmatch(parts.hostname or ""):
        raise OAuthError("invalid_redirect_uri", f"{uri} doesn't name a plain host.")
    if parts.scheme != "https" and not _loopback(uri):
        raise OAuthError("invalid_redirect_uri", f"{uri} must use https, or http on this computer.")
    return uri


def register(db: Session, meta: dict) -> tuple[OAuthClient, str | None]:
    """A new app from its registration request, and its secret if it asked for one."""
    uris = meta.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= MAX_REDIRECT_URIS:
        raise OAuthError(
            "invalid_redirect_uri", f"Give between 1 and {MAX_REDIRECT_URIS} redirect_uris."
        )
    uris = [_check_redirect_uri(u) for u in uris]
    method = meta.get("token_endpoint_auth_method") or "client_secret_basic"  # RFC 7591
    if method not in AUTH_METHODS:
        raise OAuthError("invalid_client_metadata", f"Use one of {', '.join(AUTH_METHODS)}.")
    grants = meta.get("grant_types") or ["authorization_code"]
    if not isinstance(grants, list) or not set(grants) <= {"authorization_code", "refresh_token"}:
        raise OAuthError("invalid_client_metadata", "Only authorization_code is offered.")
    responses = meta.get("response_types") or ["code"]
    if responses != ["code"]:
        raise OAuthError("invalid_client_metadata", 'Only the "code" response is offered.')
    name = meta.get("client_name")
    name = " ".join(name.split())[:100] if isinstance(name, str) and name.strip() else ""

    _clear_unused(db)
    secret = None if method == "none" else new_token()
    client = OAuthClient(
        client_id=new_token(18),
        secret_hash=hash_token(secret) if secret else None,
        name=name or "An app",
        redirect_uris=uris,
        auth_method=method,
    )
    db.add(client)
    db.flush()
    return client, secret


def _clear_unused(db: Session) -> None:
    """Registration is open to anyone, so registrations nobody approved don't pile up."""
    cutoff = utcnow() - timedelta(days=UNUSED_CLIENT_DAYS)
    used = exists().where(OAuthGrant.client_pk == OAuthClient.id)
    stale = select(OAuthClient).where(OAuthClient.created_at < cutoff, ~used).limit(200)
    for client in db.scalars(stale):
        db.delete(client)


def find_client(db: Session, client_id: str) -> OAuthClient | None:
    if not client_id or len(client_id) > 64:
        return None
    return db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))


def redirect_allowed(client: OAuthClient, uri: str) -> bool:
    """Exactly one of the app's addresses; for an app on the person's own computer
    (http://localhost or 127.0.0.1), any port, since it picks one each time (RFC 8252)."""
    if uri in client.redirect_uris:
        return True
    if not _loopback(uri):
        return False
    asked = urlsplit(uri)
    for registered in client.redirect_uris:
        known = urlsplit(registered)
        if _loopback(registered) and (known.hostname, known.path, known.query) == (
            asked.hostname,
            asked.path,
            asked.query,
        ):
            return True
    return False


# --- Asking the person -----------------------------------------------------------------


@dataclass(frozen=True)
class AuthorizeRequest:
    """A checked request to approve an app: everything the consent page shows and posts."""

    client_id: str
    client_name: str
    redirect_uri: str
    state: str
    code_challenge: str
    scope: str
    resource: str

    @property
    def sends_to(self) -> str:
        """Where the person is sent back to, for the consent page to show."""
        return urlsplit(self.redirect_uri).hostname or self.redirect_uri

    @property
    def on_this_computer(self) -> bool:
        return _loopback(self.redirect_uri)

    @property
    def sends_to_origin(self) -> str:
        """scheme://host[:port] of where the person is sent back to, from an address
        checked when the app registered (and, on this computer, any port)."""
        return origin_of(self.redirect_uri)


def origin_of(uri: str) -> str:
    parts = urlsplit(uri)
    host = (parts.hostname or "").lower()
    if not HOSTNAME.fullmatch(host) or parts.scheme not in ("https", "http"):
        raise ValueError(f"not a plain origin: {uri!r}")
    host = "[::1]" if host == "::1" else host
    return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")


def check_authorize(db: Session, params: dict[str, str], resource: str) -> AuthorizeRequest:
    """The request to approve, checked. Raises BadAuthorizeRequest when it can't go back
    to the app, and SendBack for anything else."""
    client = find_client(db, params.get("client_id", ""))
    if client is None:
        raise BadAuthorizeRequest("invalid_client", "That app isn't registered here.")
    uri = params.get("redirect_uri", "")
    if not uri and len(client.redirect_uris) == 1:
        uri = client.redirect_uris[0]
    if not uri or not redirect_allowed(client, uri):
        raise BadAuthorizeRequest(
            "invalid_request", "That app asked to send you to an address it didn't register."
        )
    state = params.get("state", "")[:500]

    def send_back(error: str, description: str) -> SendBack:
        return SendBack(error, description, uri, state)

    if params.get("response_type") != "code":
        raise send_back("unsupported_response_type", 'Only response_type "code" is offered.')
    challenge = params.get("code_challenge", "")
    if params.get("code_challenge_method") != "S256" or not 43 <= len(challenge) <= 128:
        raise send_back("invalid_request", "A PKCE code_challenge with S256 is required.")
    asked = set((params.get("scope") or "read").split()) - {OFFLINE}
    if not asked <= set(SCOPES):
        raise send_back("invalid_scope", f"Only {', '.join(SCOPES)} can be asked for.")
    wanted = params.get("resource", "")
    if wanted and wanted.rstrip("/") != resource.rstrip("/"):
        raise send_back("invalid_target", "This portal can only grant access to itself.")
    return AuthorizeRequest(
        client_id=client.client_id,
        client_name=client.name,
        redirect_uri=uri,
        state=state,
        code_challenge=challenge,
        scope=" ".join(sorted(asked or {"read"})),
        resource=resource,
    )


def granted(req: AuthorizeRequest, *, allow_writes: bool) -> str:
    """What the person's yes covers: always reading, and changes only when the app asked
    for them and the person ticked the separate box for them."""
    asked = set(req.scope.split())
    return " ".join(s for s in SCOPES if s == READ or (s in asked and allow_writes))


def approve(db: Session, user: User, req: AuthorizeRequest, *, allow_writes: bool = False) -> str:
    """The person said yes: their grant for the app (kept if they'd approved it before,
    with what this yes covers) and a one-time code for the app to trade for tokens."""
    client = find_client(db, req.client_id)
    if client is None:
        raise BadAuthorizeRequest("invalid_client", "That app isn't registered here.")
    grant = db.scalar(
        select(OAuthGrant).where(
            OAuthGrant.user_id == user.id,
            OAuthGrant.client_pk == client.id,
            OAuthGrant.revoked_at.is_(None),
        )
    )
    scope = granted(req, allow_writes=allow_writes)
    if grant is None:
        grant = OAuthGrant(user_id=user.id, client_pk=client.id, scope=scope)
        db.add(grant)
        db.flush()
    else:
        grant.scope = scope  # the newest yes decides, for the tokens it has already too
    raw = new_token()
    db.add(
        OAuthCode(
            grant_id=grant.id,
            code_hash=hash_token(raw),
            redirect_uri=req.redirect_uri,
            code_challenge=req.code_challenge,
            resource=req.resource,
            expires_at=utcnow() + CODE_LIFETIME,
        )
    )
    db.flush()
    return raw


# --- The token endpoint ----------------------------------------------------------------


def client_from(db: Session, client_id: str, secret: str | None) -> OAuthClient:
    """The app calling the token endpoint, proved as it registered to."""
    client = find_client(db, client_id)
    if client is None:
        raise OAuthError("invalid_client", "That app isn't registered here.", 401)
    if client.auth_method != "none":
        if not secret or not client.secret_hash:
            raise OAuthError("invalid_client", "This app must send its secret.", 401)
        if not tokens_equal(hash_token(secret), client.secret_hash):
            raise OAuthError("invalid_client", "That secret doesn't match.", 401)
    return client


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not 43 <= len(verifier) <= 128:
        return False
    digest = hashlib.sha256(verifier.encode("ascii", "replace")).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return tokens_equal(expected, challenge)


def exchange_code(
    db: Session, client: OAuthClient, code: str, redirect_uri: str, verifier: str, resource: str
) -> dict:
    row = db.scalar(select(OAuthCode).where(OAuthCode.code_hash == hash_token(code or "")))
    if row is None or row.grant.client_pk != client.id:
        raise OAuthError("invalid_grant", "That code isn't valid.")
    if row.used_at is not None:
        end_grant(db, row.grant)  # a code used twice was copied: end what it started
        db.commit()
        raise OAuthError("invalid_grant", "That code was already used.")
    row.used_at = utcnow()
    if as_utc(row.expires_at) <= utcnow():
        db.commit()
        raise OAuthError("invalid_grant", "That code has expired. Try connecting again.")
    if redirect_uri != row.redirect_uri:
        db.commit()
        raise OAuthError("invalid_grant", "redirect_uri doesn't match the one asked with.")
    if not _pkce_ok(verifier or "", row.code_challenge):
        db.commit()
        raise OAuthError("invalid_grant", "The code_verifier doesn't match.")
    if resource and resource.rstrip("/") != row.resource.rstrip("/"):
        db.commit()
        raise OAuthError("invalid_target", "This code is for another resource.")
    return _issue(db, row.grant)


def refresh(db: Session, client: OAuthClient, raw: str) -> dict:
    row = _token(db, raw, "refresh")
    if row is None or row.grant.client_pk != client.id:
        raise OAuthError("invalid_grant", "That refresh token isn't valid.")
    if row.used_at is not None:
        end_grant(db, row.grant)  # used twice: a copy is in someone else's hands
        db.commit()
        raise OAuthError("invalid_grant", "That refresh token was already used.")
    if row.revoked_at is not None or as_utc(row.expires_at) <= utcnow():
        raise OAuthError("invalid_grant", "That refresh token has ended. Connect again.")
    row.used_at = utcnow()
    return _issue(db, row.grant)


def _issue(db: Session, grant: OAuthGrant) -> dict:
    if grant.revoked_at is not None or not grant.user.is_active:
        db.commit()
        raise OAuthError("invalid_grant", "This app's access has been ended. Connect again.")
    now = utcnow()
    access = ACCESS_PREFIX + new_token()
    refresh_token = REFRESH_PREFIX + new_token()
    for kind, raw, life in (
        ("access", access, ACCESS_LIFETIME),
        ("refresh", refresh_token, REFRESH_LIFETIME),
    ):
        db.add(
            OAuthToken(
                grant_id=grant.id, kind=kind, token_hash=hash_token(raw), expires_at=now + life
            )
        )
    grant.last_used_at = now
    db.commit()
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_LIFETIME.total_seconds()),
        "refresh_token": refresh_token,
        "scope": grant.scope,
    }


def _token(db: Session, raw: str, kind: str) -> OAuthToken | None:
    prefix = ACCESS_PREFIX if kind == "access" else REFRESH_PREFIX
    if not raw or not raw.startswith(prefix):
        return None
    return db.scalar(
        select(OAuthToken).where(OAuthToken.token_hash == hash_token(raw), OAuthToken.kind == kind)
    )


# --- Using and ending access -----------------------------------------------------------


def authenticate(db: Session, raw: str) -> OAuthToken | None:
    """The access token for `raw` if it still works for an active person, else None."""
    row = _token(db, raw, "access")
    now = utcnow()
    if (
        row is None
        or row.revoked_at is not None
        or as_utc(row.expires_at) <= now
        or row.grant.revoked_at is not None
        or not row.grant.user.is_active
    ):
        return None
    grant = row.grant
    if grant.last_used_at is None or now - as_utc(grant.last_used_at) > TOUCH_EVERY:
        grant.last_used_at = now
        db.commit()
    return row


def end_grant(db: Session, grant: OAuthGrant) -> None:
    """End an app's access for one person: the grant and every token under it."""
    now = utcnow()
    if grant.revoked_at is None:
        grant.revoked_at = now
    db.execute(
        update(OAuthToken)
        .where(OAuthToken.grant_id == grant.id, OAuthToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )


def revoke_token(db: Session, client: OAuthClient, raw: str) -> None:
    """An app giving up a token it holds (RFC 7009): its grant ends with it. Unknown
    tokens are ignored, as the RFC asks."""
    row = _token(db, raw, "refresh") or _token(db, raw, "access")
    if row is not None and row.grant.client_pk == client.id:
        end_grant(db, row.grant)
        db.commit()


def grants_for(db: Session, user: User) -> list[OAuthGrant]:
    """The apps a person has approved and not disconnected, most recently used first."""
    q = select(OAuthGrant).where(OAuthGrant.user_id == user.id, OAuthGrant.revoked_at.is_(None))
    return sorted(db.scalars(q), key=lambda g: as_utc(g.last_used_at or g.created_at), reverse=True)
