"""The page behind each link in the weekly review email: see an item and close it.

No sign-in: the link itself says who it was sent to (app/services/review_links.py).
Opening it changes nothing; the buttons on the page do.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.usecases import review_items as cases
from app.usecases.base import NotAllowed, NotFound, UseCaseError
from app.web import render

router = APIRouter(prefix="/review/items")

LABELS = {"done": "Mark done", "add": "Add to the calendar", "reject": "Not needed"}


def _page(request: Request, token: str, status: int = 200, **ctx):
    return render(request, "review/item.html", status, token=token, labels=LABELS, **ctx)


def _gone(request: Request, token: str, exc: UseCaseError):
    status = 404 if isinstance(exc, NotFound) else 403 if isinstance(exc, NotAllowed) else 410
    return _page(request, token, status, error=exc.message, item=None)


@router.get("/{token}")
def show(request: Request, token: str, do: str = "", db: Session = Depends(get_db)):
    try:
        item = cases.show(db, token)
    except UseCaseError as exc:
        return _gone(request, token, exc)
    chosen = do if do in item.choices else (item.choices[0] if item.choices else "")
    return _page(request, token, item=item, chosen=chosen)


@router.post("/{token}")
def act(
    request: Request,
    token: str,
    choice: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    ip = request.client.host if request.client else ""
    try:
        done = cases.act(db, token, choice, note=note, ip=ip)
        item = cases.show(db, token)
    except (NotFound, NotAllowed) as exc:
        return _gone(request, token, exc)
    except cases.LinkExpired as exc:
        return _gone(request, token, exc)
    except UseCaseError as exc:
        try:
            item = cases.show(db, token)
        except UseCaseError:
            raise HTTPException(400, exc.message) from None
        return _page(request, token, 400, item=item, chosen=choice, error=exc.message)
    return _page(request, token, item=item, message=done.message)
