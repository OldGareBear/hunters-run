"""The JSON API, /api/v1: the same read use cases the MCP tools call, as plain HTTP for any
client (a React or mobile app, a script, another service).

- Who: a personal access token (`Authorization: Bearer hoa_pat_...`), or, for a page or
  app served from this site, the website's sign-in cookie. A token made in one community
  works only at that community's address.
- What: each endpoint runs one use case and returns its view as JSON. Lists come wrapped
  in an object (`{"documents": [...]}`) so fields can be added later without breaking
  clients. Dates are ISO 8601.
- Errors: `{"error": {"code": "...", "message": "..."}}`, with the use case's stable code
  (invalid, not_found, not_allowed) or unauthorized / terms_required.
- The description of all of it, for client generators: /api/v1/openapi.json.

Everything here only reads. Changes come with sign-in for apps (OAuth) in the next step.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any, TypeVar

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.routes import cases
from app.security.auth import require_api_user
from app.usecases import account, calendar, documents, duties, reservations
from app.usecases.base import Actor, NotAllowed, NotFound, UseCaseError
from app.web import path_for

PREFIX = "/api/v1"
VERSION = "1"
T = TypeVar("T")


class ApiError(Exception):
    """An answer of `{"error": {"code", "message"}}` with an HTTP status."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    @classmethod
    def of(cls, exc: UseCaseError) -> ApiError:
        status = 404 if isinstance(exc, NotFound) else 403 if isinstance(exc, NotAllowed) else 400
        return cls(status, exc.code, exc.message)


def is_api(request: Request) -> bool:
    return request.scope.get("path", "").startswith(PREFIX + "/")


def error(status: int, code: str, message: str, headers: dict[str, str] | None = None):
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status,
        headers={"Cache-Control": "no-store", **(headers or {})},
    )


def _no_store(response: Response) -> None:
    # Every answer is for one person: no shared cache may keep it.
    response.headers["Cache-Control"] = "no-store"


def _actor(request: Request, user=Depends(require_api_user)) -> Actor:
    return cases.actor(request, user)


def _run(call: Callable[[], T]) -> T:
    try:
        return call()
    except UseCaseError as exc:
        raise ApiError.of(exc) from None


router = APIRouter(prefix=PREFIX, tags=["portal"], dependencies=[Depends(_no_store)])

_ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"description": "Something in the request needs fixing (code `invalid`)."},
    401: {"description": "No working access token or sign-in (code `unauthorized`)."},
    403: {"description": "The person's role doesn't allow it (`not_allowed`, `terms_required`)."},
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "Nothing the person may see has that id (code `not_found`)."}
}


# --- Lists come wrapped, so a list can gain fields (a next page, say) later ----------


class DocumentList(BaseModel):
    documents: list[documents.DocumentView]


class SearchResults(BaseModel):
    passages: list[documents.Passage]


class EventList(BaseModel):
    events: list[calendar.EventDate]


class AmenityList(BaseModel):
    amenities: list[reservations.AmenityView]


class BookingList(BaseModel):
    reservations: list[reservations.Booking]


class DutyList(BaseModel):
    duties: list[duties.DutyDue]


# --- Endpoints ------------------------------------------------------------------------


@router.get("/me", response_model=account.Me, responses=_ERRORS, summary="Who you are")
def me(actor: Actor = Depends(_actor), db: Session = Depends(get_db)):
    """The person the request is for, their role, and what the role lets them do."""
    return _run(lambda: account.whoami(db, actor))


@router.get(
    "/me/reservations",
    response_model=BookingList,
    responses=_ERRORS,
    summary="Your upcoming reservations",
)
def my_reservations(actor: Actor = Depends(_actor), db: Session = Depends(get_db)):
    """Your amenity bookings that haven't ended, soonest first, pending ones included."""
    return {"reservations": _run(lambda: reservations.mine(db, actor))}


@router.get("/documents", response_model=DocumentList, responses=_ERRORS, summary="Documents")
def list_documents(actor: Actor = Depends(_actor), db: Session = Depends(get_db)):
    """Every document you may read, newest first."""
    return {"documents": _run(lambda: documents.list_documents(db, actor))}


@router.get(
    "/documents/search",
    response_model=SearchResults,
    responses=_ERRORS,
    summary="Search the documents",
)
def search_documents(
    q: str = Query(min_length=1, max_length=500, description="What to look for."),
    limit: int = Query(8, ge=1, le=documents.MAX_RESULTS, description="Passages to return."),
    actor: Actor = Depends(_actor),
    db: Session = Depends(get_db),
):
    """The passages that best match `q`, from documents you may read, with their page."""
    return {"passages": _run(lambda: documents.search(db, actor, q, limit=limit))}


@router.get(
    "/documents/{document_id}",
    response_model=documents.DocumentView,
    responses={**_ERRORS, **_NOT_FOUND},
    summary="One document",
)
def get_document(
    document_id: int = Path(ge=1),
    actor: Actor = Depends(_actor),
    db: Session = Depends(get_db),
):
    """A document's details. A document you may not read answers 404, as if absent."""
    return _run(lambda: documents.get_document(db, actor, document_id))


@router.get("/events", response_model=EventList, responses=_ERRORS, summary="Upcoming events")
def upcoming_events(
    days: int = Query(90, ge=1, le=calendar.MAX_DAYS, description="Days ahead, from today."),
    actor: Actor = Depends(_actor),
    db: Session = Depends(get_db),
):
    """Every date on the community calendar from today through `days` days ahead."""
    return {"events": _run(lambda: calendar.upcoming(db, actor, days=days))}


@router.get("/amenities", response_model=AmenityList, responses=_ERRORS, summary="Amenities")
def list_amenities(actor: Actor = Depends(_actor), db: Session = Depends(get_db)):
    """The amenities that can be booked, their spaces, and their rules."""
    return {"amenities": _run(lambda: reservations.amenities(db, actor))}


@router.get(
    "/spaces/{space}/open-times",
    response_model=reservations.OpenTimes,
    responses={**_ERRORS, **_NOT_FOUND},
    summary="When a space is free",
)
def open_times(
    space: str = Path(max_length=80, description="The space's slug, from /amenities."),
    day: date = Query(alias="date", description="The day, like 2027-03-01."),
    actor: Actor = Depends(_actor),
    db: Session = Depends(get_db),
):
    """The times a space is free to book on one day, in the community's time zone."""
    return _run(lambda: reservations.open_times(db, actor, space, day))


@router.get("/duties", response_model=DutyList, responses=_ERRORS, summary="Duties coming due")
def upcoming_duties(
    days: int = Query(30, ge=1, le=duties.MAX_DAYS, description="Days ahead, from today."),
    actor: Actor = Depends(_actor),
    db: Session = Depends(get_db),
):
    """Overdue duties, then those due in the next `days` days (board and management)."""
    return {"duties": _run(lambda: duties.upcoming(db, actor, days=days))}


# --- The description ------------------------------------------------------------------


def openapi(request: Request) -> dict[str, Any]:
    """The OpenAPI document for /api/v1 alone, with this community's address in it."""
    settings = get_settings()
    doc = get_openapi(
        title=f"{settings.hoa_name} portal API",
        version=VERSION,
        description=(__doc__ or "").split("\n\n", 1)[0].replace("\n", " "),
        routes=router.routes,
        servers=[{"url": path_for(request, "") or "/"}],
    )
    doc.setdefault("components", {})["securitySchemes"] = {
        "accessToken": {
            "type": "http",
            "scheme": "bearer",
            "description": "A personal access token, made on the Account page.",
        },
        "signInCookie": {
            "type": "apiKey",
            "in": "cookie",
            "name": settings.session_cookie_name,
            "description": "The website's sign-in, for pages and apps served from it.",
        },
    }
    doc["security"] = [{"accessToken": []}, {"signInCookie": []}]
    return doc


@router.get("/openapi.json", include_in_schema=False)
def openapi_json(request: Request):
    return JSONResponse(openapi(request), headers={"Cache-Control": "public, max-age=300"})
