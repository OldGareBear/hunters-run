"""FastAPI application factory."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import wake
from app.communities import community_for_scope
from app.config import get_settings
from app.db import session_factory
from app.routes import (
    account,
    admin,
    amenity_admin,
    api,
    auth,
    billing,
    blasts,
    chat,
    documents,
    duties,
    events,
    form_admin,
    forms,
    head_starts,
    hunter_notes,
    inbox,
    legal,
    mcp,
    office_admin,
    reservations,
    setup,
    trial,
    weekly_review,
)
from app.security.auth import (
    CSRF_COOKIE,
    CSRFError,
    Forbidden,
    LoginRequired,
    TermsRequired,
    TokenRejected,
    csrf_protect,
    set_csrf_cookie,
)
from app.tenancy import for_community
from app.web import FLASH_COOKIE, PREFIX_KEY, redirect, render

log = logging.getLogger(__name__)


STATIC_DIR = Path(__file__).resolve().parent / "static"

# Browsers ask for these on their own. They're answered here, before anything reads the
# database, so a page load's icon requests don't each start a copy of the app that has to
# look its community up first.
ICON_PATH = re.compile(r"/(favicon\.ico|apple-touch-icon(-\d+x\d+)?(-precomposed)?\.png)")
ICON = (STATIC_DIR / "icon.png").read_bytes()


class CommunityMiddleware:
    """Runs each request, and the background work it starts, for one community."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if scope["type"] == "http" and ICON_PATH.fullmatch(path):
            return await _icon(scope, send)
        if scope["type"] == "http" and path == wake.PATH:  # the platform's page calls it
            return await _wake(scope, send)
        at_path = scope.get(COMMUNITY_KEY)  # served at a path (PathMiddleware)
        if at_path is None and _platform_host(scope):
            return await _platform()(scope, receive, send)
        if path.startswith("/static/"):  # the same files for every community
            return await self.app(scope, receive, send)
        cid = community_for(scope) if at_path is None else at_path
        if cid is None:
            return await _no_community(scope, send)
        with for_community(cid):
            await self.app(scope, receive, send)


async def _no_community(scope, send) -> None:
    """An address under the web domain that no community uses."""
    if scope["type"] != "http":
        await send({"type": "websocket.close", "code": 1008})
        return
    body = (
        b"<!doctype html><title>Not found</title>"
        b"<p>No community uses this address. Check the link you were sent.</p>"
    )
    await send(
        {
            "type": "http.response.start",
            "status": 404,
            "headers": [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class PathMiddleware:
    """A community whose address is a path on the platform's domain, like
    https://WEB_DOMAIN/birch, runs as if at its own host: everything inside sees its
    pages at /, /login and so on, and what it sends back has the path put back on. It
    runs outside everything else, so the cookies and redirects added there get it too."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or not _platform_host(scope):
            return await self.app(scope, receive, send)
        found = community_at_path(scope)
        if found is None:
            return await self.app(scope, receive, send)
        cid, prefix = found
        if scope["type"] == "http" and scope.get("path", "").lower() == prefix:
            return await _moved(scope, send, prefix + "/")  # its address: its home page
        scope = {**_under(scope, prefix), COMMUNITY_KEY: cid}
        head = scope.get("method") == "HEAD"
        await self.app(scope, receive, _prefixed(send, prefix, head=head))


COMMUNITY_KEY = "hoa.community"


def community_at_path(scope) -> tuple[int, str] | None:
    """A community whose address is a path on the platform's domain, and that path."""
    from app.communities import community_at

    for name, value in scope.get("headers") or ():
        if name == b"host":
            return community_at(value.decode("latin-1"), scope.get("path", ""))
    return None


# Its links, redirects and cookies name paths from /, so those are rewritten on the way out.
_LINK = re.compile(rb'(\s(?:href|src|action|formaction)=["\'])/(?![/\\])')


def _under(scope, prefix: str):
    path = scope["path"][len(prefix) :] or "/"
    raw = scope.get("raw_path")
    headers = [(n, _own_cookies(v) if n == b"cookie" else v) for n, v in scope["headers"]]
    scope = {**scope, "path": path, "headers": headers, PREFIX_KEY: prefix}
    if raw is not None:
        scope["raw_path"] = raw[len(prefix.encode()) :] or b"/"
    return scope


def _own_cookies(header: bytes) -> bytes:
    """The community's own cookie of each name. A browser sends the platform's too (its
    path is /), after the community's (whose path is longer): keep the first of each."""
    seen, kept = set(), []
    for part in header.split(b";"):
        name = part.split(b"=", 1)[0].strip()
        if name not in seen:
            seen.add(name)
            kept.append(part.strip())
    return b"; ".join(kept)


def _location(value: bytes, prefix: bytes) -> bytes:
    if value.startswith(b"/") and not value.startswith((b"//", b"/\\")):
        return prefix + value
    return value


def _cookie(value: bytes, prefix: bytes) -> bytes:
    parts = value.split(b";")
    seen = False
    for i, part in enumerate(parts[1:], 1):
        key, _, path = part.strip().partition(b"=")
        if key.lower() == b"path":
            seen = True
            parts[i] = b" Path=" + prefix + (path if path != b"/" else b"")
    if not seen:
        parts.append(b" Path=" + prefix)
    return b";".join(parts)


def _prefixed(send, prefix: str, head: bool = False):
    """send, with the community's path put back on what the response names from /."""
    pre = prefix.encode()
    held: dict = {}

    def link(match: re.Match) -> bytes:
        return match.group(1) + pre + b"/"

    async def wrapped(message):
        if message["type"] == "http.response.start":
            headers, page, file = [], False, False
            for name, value in message.get("headers") or ():
                if name == b"location":
                    value = _location(value, pre)
                elif name == b"set-cookie":
                    value = _cookie(value, pre)
                elif name == b"content-type":
                    page = value.startswith(b"text/html")
                elif name == b"content-disposition":  # a file: sent as it is
                    file = True
                headers.append((name, value))
            message = {**message, "headers": headers}
            if page and not file and not head:
                held["start"], held["body"] = message, []
                return None
            return await send(message)
        if message["type"] == "http.response.body" and "start" in held:
            held["body"].append(message.get("body", b""))
            if message.get("more_body"):
                return None
            body = _LINK.sub(link, b"".join(held.pop("body")))
            start = held.pop("start")
            start["headers"] = [
                (n, str(len(body)).encode() if n == b"content-length" else v)
                for n, v in start["headers"]
            ]
            await send(start)
            return await send({"type": "http.response.body", "body": body})
        return await send(message)

    return wrapped


async def _moved(scope, send, location: str) -> None:
    query = scope.get("query_string") or b""
    target = location.encode() + (b"?" + query if query else b"")
    await _empty(send, 308, [(b"location", target), (b"cache-control", b"no-store")])


def _platform_host(scope) -> bool:
    from app.platform import is_platform_host

    for name, value in scope.get("headers") or ():
        if name == b"host":
            return is_platform_host(value.decode("latin-1"))
    return False


_platform_app = None


def _platform():
    """The platform's own pages (sign-up), for WEB_DOMAIN itself and www under it."""
    global _platform_app
    if _platform_app is None:
        from app.platform import create_platform_app

        _platform_app = create_platform_app()
    return _platform_app


def finish_response(request: Request, response):
    """Security headers, and the CSRF token a page made while rendering, on every page."""
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if get_settings().session_cookie_secure:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
        )
    if "text/html" in response.headers.get("content-type", ""):
        response.headers.setdefault("Cache-Control", "no-store")
    elif request.url.path.startswith("/static/") and response.status_code == 200:
        # asset() adds ?v=<fingerprint>, so that address never changes its contents:
        # the browser keeps it instead of asking again on every page.
        fingerprinted = "v" in request.query_params
        response.headers.setdefault(
            "Cache-Control",
            "public, max-age=31536000, immutable" if fingerprinted else "public, max-age=3600",
        )
    # Persist a CSRF token created while rendering, unless login rotated it.
    token = getattr(request.state, "csrf_token", None)
    already_set = any(
        h.startswith(f"{CSRF_COOKIE}=") for h in response.headers.getlist("set-cookie")
    )
    if token and request.cookies.get(CSRF_COOKIE) != token and not already_set:
        set_csrf_cookie(response, token)
    if getattr(request.state, "clear_flash", False):
        response.delete_cookie(FLASH_COOKIE)
    return response


async def _wake(scope, send) -> None:
    """POST /wake (app/wake.py). Nothing waits on the answer: the page has loaded."""
    if scope.get("method") != "POST":
        await _empty(send, 405, [(b"allow", b"POST")])
        return
    await run_in_threadpool(wake.wake)
    await _empty(send, 204, [(b"cache-control", b"no-store")])


async def _empty(send, status: int, headers: list) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": b""})


async def _icon(scope, send) -> None:
    head = scope.get("method") == "HEAD"
    if scope.get("method") not in ("GET", "HEAD"):
        status, body, headers = 405, b"", [(b"allow", b"GET, HEAD")]
    else:
        status, body = 200, ICON
        headers = [(b"content-type", b"image/png"), (b"cache-control", b"public, max-age=604800")]
    headers.append((b"content-length", str(len(body)).encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": b"" if head else body})


def community_for(scope) -> int | None:
    """The community a request is for, by its web address (app/communities.py)."""
    return community_for_scope(scope)


CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


def create_app() -> FastAPI:
    settings = get_settings()
    logging.basicConfig(level=logging.INFO)
    app = FastAPI(
        title=f"{settings.hoa_name} portal",
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )
    app.add_middleware(CommunityMiddleware)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    protected = [Depends(csrf_protect)]
    modules = (
        auth,
        legal,
        chat,
        documents,
        reservations,
        amenity_admin,
        forms,
        form_admin,
        duties,
        head_starts,
        events,
        hunter_notes,
        setup,
        billing,
        trial,
        inbox,
        weekly_review,
        office_admin,
        admin,
        blasts,
        account,
    )
    for module in modules:
        app.include_router(module.router, dependencies=protected)
    # Programs sign in with a bearer token and send no cookies, so there's no form to
    # forge: the MCP endpoint takes no CSRF token.
    app.include_router(mcp.router)
    # The JSON API only reads (GET), so it needs no CSRF token either. Endpoints that
    # change things must check one whenever the request signs in with the cookie.
    app.include_router(api.router)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        db = session_factory()()
        try:
            db.execute(text("SELECT 1"))
        finally:
            db.close()
        return PlainTextResponse("ok")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        return finish_response(request, await call_next(request))

    app.add_middleware(PathMiddleware)  # outermost: added last

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "Not signed in"}, status_code=401)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return redirect(f"/login?next={nxt}" if request.method == "GET" else "/login")

    @app.exception_handler(TermsRequired)
    async def _terms_required(request: Request, exc: TermsRequired):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "Agree to the terms first"}, status_code=403)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return redirect(f"/agree?next={quote(nxt)}" if request.method == "GET" else "/agree")

    @app.exception_handler(TokenRejected)
    async def _token_rejected(request: Request, exc: TokenRejected):
        headers = {"WWW-Authenticate": exc.challenge} if exc.challenge else None
        return api.error(exc.status, exc.code, exc.message, headers)

    @app.exception_handler(api.ApiError)
    async def _api_error(request: Request, exc: api.ApiError):
        return api.error(exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        if not api.is_api(request):
            return await request_validation_exception_handler(request, exc)
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ())[1:]) or "request"
        return api.error(400, "invalid", f"{where}: {first.get('msg', 'not valid')}.")

    @app.exception_handler(Forbidden)
    async def _forbidden(request: Request, exc: Forbidden):
        return render(
            request,
            "error.html",
            403,
            title="Not allowed",
            message="Your account doesn't have access to that page.",
        )

    @app.exception_handler(CSRFError)
    async def _csrf(request: Request, exc: CSRFError):
        return render(
            request,
            "error.html",
            403,
            title="Please try again",
            message="Your form expired. Go back, refresh the page and try again.",
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        if api.is_api(request):
            code = {404: "not_found", 403: "not_allowed", 405: "method_not_allowed"}
            message = str(exc.detail) if exc.detail else "That didn't work."
            return api.error(exc.status_code, code.get(exc.status_code, "error"), message)
        titles = {404: "Not found", 403: "Not allowed", 400: "Something's not right"}
        message = {
            404: "That page doesn't exist, or you don't have access to it.",
            403: "Your account doesn't have access to that.",
        }.get(exc.status_code, str(exc.detail) if exc.detail else "Please try again.")
        return render(
            request,
            "error.html",
            exc.status_code,
            title=titles.get(exc.status_code, "Error"),
            message=message,
        )

    _ = FastAPIHTTPException  # FastAPI's HTTPException subclasses Starlette's
    return app


app = create_app()
