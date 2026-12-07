"""Sign-in for apps (OAuth 2.1, as the MCP authorization spec asks), so an app like
Claude can be added by its address alone: it finds where to sign in, registers, and sends
the person here to approve it. The rules are in app/services/oauth.py.

- /.well-known/oauth-protected-resource[/mcp]: what the MCP server is and who signs in
  for it (RFC 9728).
- /.well-known/oauth-authorization-server, and the same at openid-configuration: where
  to register, approve and get tokens (RFC 8414). A community served at a path on the
  platform's domain is found by the openid-configuration address under its path.
- /oauth/register, /oauth/authorize (the consent page), /oauth/token, /oauth/revoke.

Each community is its own issuer, at its own address.
"""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.audit import audit
from app.config import get_settings
from app.db import get_db
from app.mcp import tools as mcp_tools
from app.models import User
from app.security.auth import csrf_protect, current_user_optional
from app.security.headers import csp_sending_forms_to
from app.services import oauth, terms
from app.usecases.base import Actor
from app.web import public_url, redirect, render

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
MAX_REGISTRATION = 16 * 1024
FIELDS = (
    "client_id",
    "redirect_uri",
    "response_type",
    "state",
    "code_challenge",
    "code_challenge_method",
    "scope",
    "resource",
)


def _issuer(request: Request) -> str:
    return public_url(request, "")


def _resource(request: Request) -> str:
    return public_url(request, "/mcp")


def _error(exc: oauth.OAuthError) -> JSONResponse:
    headers = dict(NO_STORE)
    if exc.status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="oauth"'
    return JSONResponse(
        {"error": exc.error, "error_description": exc.description}, exc.status, headers=headers
    )


# --- Discovery -------------------------------------------------------------------------


@router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
@router.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
def protected_resource(request: Request):
    return JSONResponse(
        {
            "resource": _resource(request),
            "authorization_servers": [_issuer(request)],
            "scopes_supported": list(oauth.SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": f"{get_settings().hoa_name} portal",
        },
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
@router.get("/.well-known/openid-configuration", include_in_schema=False)
def authorization_server(request: Request):
    methods = list(oauth.AUTH_METHODS)
    return JSONResponse(
        {
            "issuer": _issuer(request),
            "authorization_endpoint": public_url(request, "/oauth/authorize"),
            "token_endpoint": public_url(request, "/oauth/token"),
            "registration_endpoint": public_url(request, "/oauth/register"),
            "revocation_endpoint": public_url(request, "/oauth/revoke"),
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": methods,
            "revocation_endpoint_auth_methods_supported": methods,
            "scopes_supported": [*oauth.SCOPES, oauth.OFFLINE],
            "authorization_response_iss_parameter_supported": True,
        },
        headers={"Cache-Control": "public, max-age=300"},
    )


# --- Registration ----------------------------------------------------------------------


@router.post("/oauth/register", include_in_schema=False)
async def register(request: Request, db: Session = Depends(get_db)):
    body = await request.body()
    if len(body) > MAX_REGISTRATION:
        return _error(oauth.OAuthError("invalid_client_metadata", "That request is too large."))
    try:
        meta = json.loads(body or b"{}")
        if not isinstance(meta, dict):
            raise ValueError
    except ValueError:
        return _error(oauth.OAuthError("invalid_client_metadata", "Send a JSON object."))
    try:
        client, secret = oauth.register(db, meta)
    except oauth.OAuthError as exc:
        return _error(exc)
    audit(
        db,
        "oauth.client_registered",
        target_type="oauth_client",
        target_id=client.id,
        request=request,
        name=client.name,
    )
    db.commit()
    answer: dict[str, Any] = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.timestamp()),
        "client_name": client.name,
        "redirect_uris": client.redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": client.auth_method,
    }
    if secret:
        answer |= {"client_secret": secret, "client_secret_expires_at": 0}
    return JSONResponse(answer, 201, headers=NO_STORE)


# --- The consent page ------------------------------------------------------------------


def _back_to_app(uri: str, issuer: str, **params: str) -> RedirectResponse:
    """Send the browser back to the app's own address with the answer added."""
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(k, v) for k, v in params.items() if v] + [("iss", issuer)]
    target = urlunsplit(parts._replace(query=urlencode(query)))
    return RedirectResponse(target, status_code=303, headers=NO_STORE)


def _send_back(request: Request, exc: oauth.SendBack) -> RedirectResponse:
    return _back_to_app(
        exc.redirect_uri,
        _issuer(request),
        error=exc.error,
        error_description=exc.description,
        state=exc.state,
    )


def _changes(req: oauth.AuthorizeRequest, user: User) -> list[str]:
    """The changes the app asked to make that this person could allow: each one a tool
    they may already use on the website. Empty when the app only asked to read."""
    if oauth.WRITE not in req.scope.split():
        return []
    return [t.consent for t in mcp_tools.changes_for(Actor(user))]


def _problem(request: Request, message: str):
    return render(request, "error.html", 400, title="Can't connect that app", message=message)


@router.get("/oauth/authorize", include_in_schema=False)
def authorize_form(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user_optional),
):
    params = {k: request.query_params.get(k, "") for k in FIELDS}
    try:
        req = oauth.check_authorize(db, params, _resource(request))
    except oauth.BadAuthorizeRequest as exc:
        return _problem(request, exc.description)
    except oauth.SendBack as exc:
        return _send_back(request, exc)
    here = request.url.path + "?" + request.url.query
    if user is None:
        return redirect(f"/login?next={quote(here, safe='')}")
    if terms.needed(user):
        return redirect(f"/agree?next={quote(here, safe='')}")
    page = render(request, "oauth/consent.html", req=req, user=user, changes=_changes(req, user))
    # Allow (and Don't allow) answer with a redirect back to the app's own site, which
    # the browser only follows if this page's policy lets its form end up there.
    page.headers["Content-Security-Policy"] = csp_sending_forms_to(req.sends_to_origin)
    return page


@router.post("/oauth/authorize", include_in_schema=False, dependencies=[Depends(csrf_protect)])
async def authorize(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user_optional),
):
    form = await request.form()
    params = {k: str(form.get(k, "")) for k in FIELDS} | {
        "response_type": "code",
        "code_challenge_method": "S256",
    }
    if user is None:
        return redirect("/login")
    if terms.needed(user):
        return redirect("/agree")
    try:
        req = oauth.check_authorize(db, params, _resource(request))
    except oauth.BadAuthorizeRequest as exc:
        return _problem(request, exc.description)
    except oauth.SendBack as exc:
        return _send_back(request, exc)
    if form.get("decision") != "allow":
        return _back_to_app(
            req.redirect_uri,
            _issuer(request),
            error="access_denied",
            error_description="You didn't approve it.",
            state=req.state,
        )
    allow_writes = form.get("changes") == "allow" and bool(_changes(req, user))
    code = oauth.approve(db, user, req, allow_writes=allow_writes)
    audit(
        db,
        "oauth.approved",
        actor=user,
        target_type="oauth_client",
        target_id=req.client_id,
        request=request,
        app=req.client_name,
        sends_to=req.sends_to,
        scope=oauth.granted(req, allow_writes=allow_writes),
    )
    db.commit()
    return _back_to_app(req.redirect_uri, _issuer(request), code=code, state=req.state)


# --- Tokens ----------------------------------------------------------------------------


def _client_credentials(request: Request, form) -> tuple[str, str | None]:
    """The app's id and secret, from HTTP Basic or the form (client_secret_post)."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "basic" and value:
        try:
            pair = base64.b64decode(value.strip()).decode()
        except (ValueError, UnicodeDecodeError):
            raise oauth.OAuthError(
                "invalid_client", "That Basic header isn't valid.", 401
            ) from None
        client_id, _, secret = pair.partition(":")
        return unquote(client_id), unquote(secret)
    return str(form.get("client_id", "")), (
        str(form["client_secret"]) if form.get("client_secret") else None
    )


@router.post("/oauth/token", include_in_schema=False)
async def token(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    try:
        client_id, secret = _client_credentials(request, form)
        client = oauth.client_from(db, client_id, secret)
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            answer = oauth.exchange_code(
                db,
                client,
                str(form.get("code", "")),
                str(form.get("redirect_uri", "")),
                str(form.get("code_verifier", "")),
                str(form.get("resource", "")),
            )
        elif grant_type == "refresh_token":
            answer = oauth.refresh(db, client, str(form.get("refresh_token", "")))
        else:
            raise oauth.OAuthError(
                "unsupported_grant_type", "Use authorization_code or refresh_token."
            )
    except oauth.OAuthError as exc:
        return _error(exc)
    return JSONResponse(answer, headers=NO_STORE)


@router.post("/oauth/revoke", include_in_schema=False)
async def revoke(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    try:
        client_id, secret = _client_credentials(request, form)
        client = oauth.client_from(db, client_id, secret)
    except oauth.OAuthError as exc:
        return _error(exc)
    oauth.revoke_token(db, client, str(form.get("token", "")))
    return JSONResponse({}, headers=NO_STORE)
