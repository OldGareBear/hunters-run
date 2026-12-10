"""The home page people land on after signing in: a thin page over the dashboard use case
(app/usecases/dashboard.py), plus the one button on it that changes something, marking a
duty done, which runs the same use case as the Duties page and Hunter's tools."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.routes.cases import actor, run
from app.security.auth import require_perm, require_user
from app.services import events as event_svc
from app.usecases import dashboard
from app.usecases import duties as duties_uc
from app.web import render

router = APIRouter()


@router.get("/")
def home(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    view = dashboard.home(db, actor(request, user))
    return render(
        request,
        "home/dashboard.html",
        dash=view,
        kinds=event_svc.KINDS,
    )


@router.post("/home/duties/{duty_id}/done")
def duty_done(
    request: Request,
    duty_id: int,
    due: str = Form(...),
    user: User = Depends(require_perm(Perm.DUTIES_MANAGE)),
    db: Session = Depends(get_db),
):
    try:
        day = date.fromisoformat(due)
    except ValueError:
        raise HTTPException(400, "That isn't a date.") from None
    return run("/#duties", lambda: duties_uc.mark_done(db, actor(request, user), duty_id, day))
