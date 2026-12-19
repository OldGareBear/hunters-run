"""Hunter's head start on a duty, on the duty's own page: choose what Hunter prepares,
start it, and send or set aside what it proposes. See app/usecases/head_starts.py."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.background import run_later
from app.db import get_db, session_factory
from app.models import User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.usecases import head_starts as hs
from app.usecases import runway as rw
from app.usecases.base import NotAllowed, NotFound
from app.web import render

router = APIRouter(prefix="/duties")
board = require_perm(Perm.HEAD_STARTS)


def run_head_start(head_start_id: int) -> None:
    """Prepare it after the response (in-process; on AWS the tasks function does this)."""
    from app.services.helpers import runs

    db = session_factory()()
    try:
        runs.run(db, head_start_id)
    finally:
        db.close()


@router.post("/{duty_id}/helper")
def set_skill(
    request: Request,
    duty_id: int,
    recipe: str = Form(""),
    note: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    """Choose what Hunter can prepare for this duty, and the board's note on it."""
    return cases.run(
        f"/duties/{duty_id}#head-start",
        lambda: hs.set_skill(db, cases.actor(request, user), duty_id, skill=recipe, note=note),
    )


@router.post("/{duty_id}/helper/when")
def set_trigger(
    request: Request,
    duty_id: int,
    on: str = Form(""),
    days: str = Form("0"),
    step: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    """Say when Hunter starts it: days before each due date, when a step is marked done,
    or only when someone presses Run now."""
    trigger = {"on": on, "days": days, "step": step}
    return cases.run(
        f"/duties/{duty_id}#head-start",
        lambda: hs.set_trigger(db, cases.actor(request, user), duty_id, trigger=trigger),
    )


@router.post("/{duty_id}/head-start")
def start(
    request: Request,
    background: BackgroundTasks,
    duty_id: int,
    change: str = Form(""),
    due: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    """Have Hunter prepare the duty's next due date (or `due`, to redo that one's
    packet), now, in the background."""
    try:
        day = date.fromisoformat(due) if due else None
    except ValueError:
        raise HTTPException(400, "That isn't a date.") from None

    def call():
        done = hs.start(db, cases.actor(request, user), duty_id, change=change, due=day)
        run_later(background, "head-start", run_head_start, head_start_id=done.id)
        return done

    back = rw.back(db, duty_id, day) if day else f"/duties/{duty_id}#runway"
    return cases.run(back, call)


@router.post("/{duty_id}/helper/pause")
def pause(
    request: Request,
    duty_id: int,
    paused: str = Form("yes"),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    """Pause the duty's automation, or turn it back on."""
    return cases.run(
        f"/duties/{duty_id}#head-start",
        lambda: hs.set_paused(db, cases.actor(request, user), duty_id, paused=paused == "yes"),
    )


@router.post("/head-start/items/{item_id}/send")
def send(
    request: Request,
    item_id: int,
    subject: str = Form(""),
    body: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    """Send a proposed email to the board, as the board member worded it."""
    back = _back(db, item_id)
    return cases.run(
        back,
        lambda: hs.send_email(db, cases.actor(request, user), item_id, subject=subject, body=body),
    )


@router.post("/head-start/items/{item_id}/set-aside")
def set_aside(
    request: Request, item_id: int, user: User = Depends(board), db: Session = Depends(get_db)
):
    back = _back(db, item_id)
    return cases.run(back, lambda: hs.set_aside(db, cases.actor(request, user), item_id))


@router.get("/head-start/items/{item_id}/file")
def download(
    request: Request, item_id: int, user: User = Depends(board), db: Session = Depends(get_db)
):
    try:
        name, content_type, data = hs.download(db, cases.actor(request, user), item_id)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    return Response(
        data,
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/head-start/items/{item_id}/page")
def page(
    request: Request, item_id: int, user: User = Depends(board), db: Session = Depends(get_db)
):
    """Read a page Hunter prepared (the month's newsletter), as owners would see it."""
    try:
        view = hs.page(db, cases.actor(request, user), item_id)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    return render(
        request,
        "duties/newsletter.html",
        item=view.item,
        issue=view.item.data,
        duty_id=view.duty_id,
        duty_title=view.duty_title,
        user=user,
    )


@router.get("/head-start/items/{item_id}/print")
def print_page(
    request: Request, item_id: int, user: User = Depends(board), db: Session = Depends(get_db)
):
    """The same page laid out for paper, without the board's notes."""
    try:
        view = hs.page(db, cases.actor(request, user), item_id)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    return render(request, "duties/newsletter_print.html", item=view.item, issue=view.item.data)


def _back(db: Session, item_id: int) -> str:
    from sqlalchemy import select

    from app.models import HeadStart, HeadStartItem

    found = db.execute(
        select(HeadStart.duty_id, HeadStart.due)
        .join(HeadStartItem, HeadStartItem.head_start_id == HeadStart.id)
        .where(HeadStartItem.id == item_id)
    ).first()
    if found is None:
        raise HTTPException(404)
    return rw.back(db, found.duty_id, found.due)
