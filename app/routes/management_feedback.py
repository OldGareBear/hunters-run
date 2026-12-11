"""Feedback on management on the web: the owners' page (what it's for, and a note to the
board) and the board's page of every note. The work is in
app/usecases/management_feedback.py; this module only takes the form and draws the page."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.services import management_feedback as svc
from app.usecases import management_feedback as uc
from app.usecases.base import NotAllowed, NotFound, UseCaseError
from app.web import redirect, render, templates

router = APIRouter(prefix="/feedback-on-management")
owner = require_perm(Perm.MANAGEMENT_FEEDBACK_GIVE)
board = require_perm(Perm.MANAGEMENT_FEEDBACK_READ)

templates.env.globals.update(management_feedback_on=svc.enabled)


def _page(request: Request, user: User, db: Session, status: int = 200, **ctx):
    try:
        page = uc.owner_page(db, cases.actor(request, user))
    except NotFound:
        raise HTTPException(404) from None
    return render(request, "management_feedback/index.html", status, page=page,
                  max_chars=uc.MAX_CHARS, **ctx)  # fmt: skip


@router.get("")
def index(request: Request, user: User = Depends(owner), db: Session = Depends(get_db)):
    return _page(request, user, db)


@router.post("")
def send(
    request: Request,
    text: str = Form(""),
    user: User = Depends(owner),
    db: Session = Depends(get_db),
):
    try:
        done = uc.send(db, cases.actor(request, user), text=text)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    except UseCaseError as exc:
        db.rollback()
        return _page(request, user, db, 400, error=exc.message, text=text)
    return redirect("/feedback-on-management", done.message)


@router.get("/all")
def board_page(request: Request, user: User = Depends(board), db: Session = Depends(get_db)):
    try:
        notes = uc.board_list(db, cases.actor(request, user))
    except NotFound:
        raise HTTPException(404) from None
    return render(request, "management_feedback/board.html", notes=notes)
