"""Automations on the web: the list, writing one in plain words, its card and log, and
approving a forward. The work is in app/usecases/automations.py; this module only takes
the form and draws the page."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.services import automations as svc
from app.usecases import automations as uc
from app.usecases.base import NotAllowed, NotFound, UseCaseError
from app.web import redirect, render, templates

router = APIRouter(prefix="/automations")
manage = require_perm(Perm.AUTOMATIONS_MANAGE)

templates.env.globals.update(automations_on=svc.enabled)


def _or_404(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None


def _list(request: Request, user: User, db: Session, status: int = 200, **ctx):
    actor = cases.actor(request, user)
    return render(
        request, "automations/index.html", status,
        automations=_or_404(uc.everything, db, actor),
        waiting=_or_404(uc.waiting, db, actor),
        reach=_or_404(uc.management_reach, db, actor),
        held=uc.held_mail(db, actor),
        max_chars=uc.MAX_WROTE, **ctx,
    )  # fmt: skip


def _card(request: Request, user: User, db: Session, automation_id: int, status=200, **ctx):
    actor = cases.actor(request, user)
    view = _or_404(uc.one, db, actor, automation_id)
    reach = _or_404(uc.management_reach, db, actor)
    return render(request, "automations/show.html", status, a=view, reach=reach,
                  max_chars=uc.MAX_WROTE, **ctx)  # fmt: skip


@router.get("")
def index(request: Request, user: User = Depends(manage), db: Session = Depends(get_db)):
    return _list(request, user, db)


@router.post("")
def write(
    request: Request,
    wrote: str = Form(""),
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    try:
        done = _or_404(uc.write, db, cases.actor(request, user), wrote=wrote)
    except UseCaseError as exc:
        db.rollback()
        return _list(request, user, db, 400, error=exc.message, wrote=wrote)
    return redirect(f"/automations/{done.id}", done.message)


@router.get("/runs/{run_id}")
def show_run(
    request: Request, run_id: int, user: User = Depends(manage), db: Session = Depends(get_db)
):
    view = _or_404(uc.run, db, cases.actor(request, user), run_id)
    return render(request, "automations/run.html", r=view)


@router.post("/runs/{run_id}/{choice}")
def decide(
    request: Request,
    run_id: int,
    choice: str,
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    if choice not in ("approve", "decline"):
        raise HTTPException(404)
    try:
        done = _or_404(uc.decide, db, cases.actor(request, user), run_id,
                       approve=choice == "approve")  # fmt: skip
    except UseCaseError as exc:
        db.rollback()
        return redirect(f"/automations/runs/{run_id}", exc.message, "error")
    return redirect(f"/automations/runs/{run_id}", done.message)


@router.get("/{automation_id}")
def show(
    request: Request, automation_id: int, user: User = Depends(manage),
    db: Session = Depends(get_db),
):  # fmt: skip
    return _card(request, user, db, automation_id)


@router.post("/{automation_id}/words")
def rewrite(
    request: Request,
    automation_id: int,
    wrote: str = Form(""),
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    try:
        done = _or_404(uc.rewrite, db, cases.actor(request, user), automation_id, wrote=wrote)
    except UseCaseError as exc:
        db.rollback()
        return _card(request, user, db, automation_id, 400, error=exc.message, wrote=wrote)
    return redirect(f"/automations/{automation_id}", done.message)


@router.post("/held/{held_id}/accept")
def accept_mail(
    request: Request, held_id: int, user: User = Depends(manage), db: Session = Depends(get_db)
):
    try:
        done = _or_404(uc.accept_mail, db, cases.actor(request, user), held_id)
    except UseCaseError as exc:
        db.rollback()
        return redirect("/automations", exc.message, "error")
    return redirect("/automations", done.message)


@router.post("/check-now")
def check_now(request: Request, user: User = Depends(manage), db: Session = Depends(get_db)):
    try:
        done = uc.check_now(db, cases.actor(request, user))
    except UseCaseError as exc:
        db.rollback()
        return redirect("/automations", exc.message, "error")
    return redirect("/automations", done.message)


@router.post("/{automation_id}/run-now")
def run_now(
    request: Request, automation_id: int, user: User = Depends(manage),
    db: Session = Depends(get_db),
):  # fmt: skip
    try:
        done = _or_404(uc.run_now, db, cases.actor(request, user), automation_id)
    except UseCaseError as exc:
        db.rollback()
        return redirect(f"/automations/{automation_id}", exc.message, "error")
    return redirect(f"/automations/{automation_id}", done.message)


@router.post("/{automation_id}/try")
def try_it(
    request: Request, automation_id: int, user: User = Depends(manage),
    db: Session = Depends(get_db),
):  # fmt: skip
    actor = cases.actor(request, user)
    try:
        a = _or_404(uc.one, db, actor, automation_id, runs=0)
        if a.trigger == "schedule":
            shown = _or_404(uc.preview, db, actor, automation_id)
            return _card(request, user, db, automation_id, preview=shown, tried=True)
        trials = _or_404(uc.try_it, db, actor, automation_id)
    except UseCaseError as exc:
        db.rollback()
        return _card(request, user, db, automation_id, 400, error=exc.message)
    return _card(request, user, db, automation_id, trials=trials, tried=True)


@router.post("/{automation_id}/{status}")
def set_status(
    request: Request,
    automation_id: int,
    status: str,
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    if status not in (svc.ON, svc.PAUSED, svc.OFF):
        raise HTTPException(404)
    try:
        done = _or_404(uc.set_status, db, cases.actor(request, user), automation_id,
                       status=status)  # fmt: skip
    except UseCaseError as exc:
        db.rollback()
        return redirect(f"/automations/{automation_id}", exc.message, "error")
    return redirect(f"/automations/{automation_id}", done.message)
