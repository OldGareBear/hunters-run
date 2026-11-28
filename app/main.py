"""FastAPI application factory."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import HTTPException as FastAPIHTTPException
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
    auth,
    billing,
    blasts,
    chat,
    documents,
    duties,
    events,
    form_admin,
    forms,
    hunter_notes,
    inbox,
    legal,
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
    csrf_protect,
    set_csrf_cookie,
)
from app.tenancy import for_community
from app.web import FLASH_COOKIE, redirect, render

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
        if _platform_host(scope):
            return await _platform()(scope, receive, send)
        if path.startswith("/static/"):  # the same files for every community
            return await self.app(scope, receive, send)
        cid = community_for(scope)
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
