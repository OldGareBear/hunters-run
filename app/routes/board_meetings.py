"""The board's meetings page: the board's own calendar, connected by its private address,
and the note every board member gets before each meeting. Board only."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.usecases import board_meetings as uc
from app.usecases.base import Done, NotAllowed, NotFound, UseCaseError
from app.web import redirect, render

router = APIRouter(prefix="/board-meetings")
board = require_perm(Perm.BOARD_CALENDAR)
BACK = "/board-meetings"


def _run(call: Callable[[], Done]):
    try:
        done = call()
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    except UseCaseError as exc:
        return redirect(BACK, exc.message, "error")
    return redirect(BACK, done.message)


@router.get("")
def index(request: Request, user: User = Depends(board), db: Session = Depends(get_db)):
    return render(
        request, "board_meetings/index.html", page=uc.page(db, cases.actor(request, user))
    )


@router.post("/connect")
def connect(
    request: Request,
    address: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    return _run(lambda: uc.connect(db, cases.actor(request, user), address=address))


@router.post("/disconnect")
def disconnect(request: Request, user: User = Depends(board), db: Session = Depends(get_db)):
    return _run(lambda: uc.disconnect(db, cases.actor(request, user)))


@router.post("/sync")
def sync(request: Request, user: User = Depends(board), db: Session = Depends(get_db)):
    return _run(lambda: uc.sync_now(db, cases.actor(request, user)))


@router.post("/sample")
def sample(request: Request, user: User = Depends(board), db: Session = Depends(get_db)):
    return _run(lambda: uc.email_me_a_sample(db, cases.actor(request, user)))


@router.post("/preview")
def preview(request: Request, user: User = Depends(board), db: Session = Depends(get_db)):
    return _run(lambda: uc.email_me_a_preview(db, cases.actor(request, user)))
