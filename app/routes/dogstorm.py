"""Dogstorm: a dog-gods conquest game, an Easter egg at the platform's own address.

https://WEB_DOMAIN/dogstorm serves one self-contained page. It is public on purpose and
touches nothing else: no sign-in, no session or CSRF cookie, no community. A game on one
device lives in the visitor's own browser.

A game played online, in a room friends join with a short code, goes through the JSON
API under /dogstorm/api. This module only takes requests in and sends answers out; the
rooms are app/usecases/dogstorm_rooms.py and the rules app/games/dogstorm.py. A player's
seat is a token their page sends in the X-Dogstorm-Seat header, never a cookie.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from app.db import get_db
from app.security.auth import client_ip
from app.usecases import dogstorm_rooms as rooms
from app.usecases.base import NotAllowed, NotFound, UseCaseError

PAGE = Path(__file__).resolve().parent.parent / "games" / "dogstorm.html"
PATHS = ("/dogstorm", "/dogstorm/")

router = APIRouter()

_SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)


@lru_cache(maxsize=1)
def page() -> tuple[str, str]:
    """The page, and the content security policy that lets only its own script run.

    The game is one file with its script inline, so the policy names that script by its
    hash instead of allowing inline scripts in general. Its styles are inline too, and
    its fonts come from Google Fonts."""
    html = PAGE.read_text(encoding="utf-8")
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"
        for s in _SCRIPT.findall(html)
    )
    csp = (
        "default-src 'none'; "
        f"script-src {hashes}; connect-src 'self'; "
        "style-src 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return html, csp


def dogstorm() -> HTMLResponse:
    html, csp = page()
    return HTMLResponse(
        html,
        headers={"Content-Security-Policy": csp, "Cache-Control": "public, max-age=300"},
    )


for _path in PATHS:
    router.add_api_route(_path, dogstorm, methods=["GET"], include_in_schema=False)


# --- Rooms ----------------------------------------------------------------------------------

API = "/dogstorm/api/rooms"
SEAT_HEADER = "x-dogstorm-seat"
_STATUS = {NotFound: 404, NotAllowed: 403, rooms.TooManyRooms: 429, rooms.NameTaken: 409}


def _json(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status, headers={"Cache-Control": "no-store"})


def _error(exc: UseCaseError) -> JSONResponse:
    status = next((code for kind, code in _STATUS.items() if isinstance(exc, kind)), 400)
    return _json({"error": exc.code, "message": exc.message}, status)


def _foreign(request: Request) -> bool:
    """A request another site's page sent. There's no cookie to steal, but rooms are for
    this page alone."""
    origin = request.headers.get("origin")
    return origin is not None and origin.split("://", 1)[-1] != request.headers.get("host")


def _seat(request: Request) -> str:
    return request.headers.get(SEAT_HEADER, "")[:200]


@router.post(API, include_in_schema=False)
def create_room(
    request: Request, body: dict = Body(default_factory=dict), db: Session = Depends(get_db)
):
    if _foreign(request):
        return _json(
            {"error": "foreign", "message": "Requests from other sites aren't accepted."}, 403
        )
    try:
        joined = rooms.create_room(
            db,
            str(body.get("name", "")),
            ip=client_ip(request),
            device=str(body.get("device") or ""),
        )
    except UseCaseError as exc:
        return _error(exc)
    return _json(asdict(joined))


@router.post(API + "/{code}/join", include_in_schema=False)
def join_room(
    code: str,
    request: Request,
    body: dict = Body(default_factory=dict),
    db: Session = Depends(get_db),
):
    if _foreign(request):
        return _json(
            {"error": "foreign", "message": "Requests from other sites aren't accepted."}, 403
        )
    try:
        joined = rooms.join_room(
            db, code, str(body.get("name", "")), device=str(body.get("device") or "")
        )
    except UseCaseError as exc:
        return _error(exc)
    return _json(asdict(joined))


@router.get(API + "/{code}", include_in_schema=False)
def get_room(code: str, request: Request, since: int | None = None, db: Session = Depends(get_db)):
    try:
        room = rooms.get_room(db, code, _seat(request), since=since)
    except UseCaseError as exc:
        return _error(exc)
    if room is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    return _json({"room": asdict(room)})


@router.post(API + "/{code}/act", include_in_schema=False)
def act(
    code: str,
    request: Request,
    body: dict = Body(default_factory=dict),
    db: Session = Depends(get_db),
):
    if _foreign(request):
        return _json(
            {"error": "foreign", "message": "Requests from other sites aren't accepted."}, 403
        )
    try:
        moved = rooms.act(db, code, _seat(request), body.get("action"))
    except UseCaseError as exc:
        return _error(exc)
    return _json(asdict(moved))
