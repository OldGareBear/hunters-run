"""Polls on the web: the list by year (and the board's drafts), a poll's page (vote, or
see the results with a pie chart once it closes), and the board's forms to draft, edit
and publish one and to move an open poll's closing time. The work is in
app/usecases/polls.py; this module only takes the form and draws the page."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from itertools import groupby

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db, session_factory
from app.models import User
from app.permissions import Perm, has_perm
from app.routes import cases
from app.security.auth import require_perm, require_user
from app.services.polls import MAX_OPTIONS, local_now
from app.tenancy import current_community_id
from app.usecases import polls as uc
from app.usecases.base import Actor, NotAllowed, NotFound, UseCaseError
from app.web import kick_outbox, redirect, render, templates

router = APIRouter(prefix="/polls")
board = require_perm(Perm.POLLS_CREATE)
SHOWN_OPTIONS = 6  # answer fields shown at first; the rest wait under "More answers"


# --- The notice on every page ------------------------------------------------------------


def poll_notice(user: User | None) -> tuple[uc.PollSummary, ...]:
    """Open polls the signed-in owner hasn't voted in, for the notice at the top of
    every page and the count beside Polls in the menu."""
    if user is None or not has_perm(user, Perm.POLLS_VOTE) or current_community_id() is None:
        return ()
    with session_factory()() as db:
        return uc.waiting_for_me(db, Actor(user))


templates.env.globals.update(poll_notice=poll_notice)


# --- The pie chart --------------------------------------------------------------------------


@dataclass(frozen=True)
class Slice:
    n: int  # colour index
    label: str
    votes: int
    percent: float
    path: str  # SVG path in a 2x2 box centred on 0,0; "" when the slice is the whole pie


def pie(results: tuple[uc.Result, ...]) -> list[Slice]:
    """Slices for the options that got votes, starting at 12 o'clock, clockwise."""
    total = sum(r.votes for r in results)
    out: list[Slice] = []
    if not total:
        return out
    angle = -math.pi / 2
    for n, r in enumerate(results):
        if not r.votes:
            continue
        sweep = 2 * math.pi * r.votes / total
        path = ""
        if r.votes < total:
            x1, y1 = math.cos(angle), math.sin(angle)
            x2, y2 = math.cos(angle + sweep), math.sin(angle + sweep)
            large = 1 if sweep > math.pi else 0
            path = f"M0 0 L{x1:.4f} {y1:.4f} A1 1 0 {large} 1 {x2:.4f} {y2:.4f} Z"
        out.append(Slice(n=n % MAX_OPTIONS, label=r.label, votes=r.votes, percent=r.percent,
                         path=path))  # fmt: skip
        angle += sweep
    return out


# --- Pages ----------------------------------------------------------------------------------


@router.get("")
def index(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    polls = uc.list_polls(db, cases.actor(request, user))
    published = [p for p in polls if not p.is_draft]
    by_year = [(year, list(group)) for year, group in groupby(published, key=lambda p: p.year)]
    return render(
        request,
        "polls/index.html",
        drafts=[p for p in polls if p.is_draft],
        by_year=by_year,
        may_create=has_perm(user, Perm.POLLS_CREATE),
    )


def _form(request: Request, status: int = 200, error: str = "", poll_id: int = 0, **values):
    """The draft form: blank (or as sent back with what to fix) for a new poll, or
    filled in for editing draft `poll_id`."""
    if not values:
        soon = local_now() + timedelta(days=7)
        values = {"closes_on": soon.date().isoformat(), "closes_time": "20:00", "options": []}
    options = list(values.get("options") or [])
    options += [""] * (MAX_OPTIONS - len(options))
    return render(
        request,
        "polls/new.html",
        status,
        error=error,
        poll_id=poll_id,
        v=values,
        options=options[:MAX_OPTIONS],
        shown=SHOWN_OPTIONS,
    )


@router.get("/new")
def new(request: Request, user: User = Depends(board)):
    return _form(request)


@router.post("")
def create(
    request: Request,
    background_tasks: BackgroundTasks,
    question: str = Form(""),
    background: str = Form(""),
    option: list[str] = Form(default=[]),
    closes_on: str = Form(""),
    closes_time: str = Form(""),
    action: str = Form("draft"),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    publish = action == "publish"
    try:
        done = uc.create_poll(
            db,
            cases.actor(request, user),
            question=question,
            background=background,
            options=option,
            closes_on=closes_on,
            closes_time=closes_time,
            publish=publish,
        )
    except NotAllowed:
        raise HTTPException(403) from None
    except UseCaseError as exc:
        db.rollback()
        return _form(
            request,
            400,
            exc.message,
            question=question,
            background=background,
            options=[o for o in option if o.strip()],
            closes_on=closes_on,
            closes_time=closes_time,
        )
    if publish:
        kick_outbox(background_tasks)
    return redirect(f"/polls/{done.id}", done.message)


def _local(poll: uc.PollView) -> dict[str, str]:
    when = poll.summary.closes_at.astimezone(local_now().tzinfo)
    return {"closes_on": when.date().isoformat(), "closes_time": when.strftime("%H:%M")}


def _viewed(request: Request, user: User, db: Session, poll_id: int) -> uc.PollView:
    try:
        return uc.get_poll(db, cases.actor(request, user), poll_id)
    except NotFound:
        raise HTTPException(404) from None


@router.get("/{poll_id}/edit")
def edit(
    request: Request, poll_id: int, user: User = Depends(board), db: Session = Depends(get_db)
):
    poll = _viewed(request, user, db, poll_id)
    if poll.may_edit:
        return _form(
            request,
            poll_id=poll_id,
            question=poll.summary.question,
            background=poll.background,
            options=[c.label for c in poll.choices],
            **_local(poll),
        )
    if poll.may_change_close:
        return render(request, "polls/closing.html", poll=poll, p=poll.summary, v=_local(poll))
    return redirect(f"/polls/{poll_id}", "This poll has closed, so it can't change.", "error")


@router.post("/{poll_id}/edit")
def save(
    request: Request,
    poll_id: int,
    question: str | None = Form(None),
    background: str | None = Form(None),
    option: list[str] | None = Form(None),
    closes_on: str = Form(""),
    closes_time: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    actor = cases.actor(request, user)
    try:
        done = uc.update_poll(
            db,
            actor,
            poll_id,
            question=question,
            background=background,
            options=option,
            closes_on=closes_on,
            closes_time=closes_time,
        )
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    except UseCaseError as exc:
        db.rollback()
        poll = uc.get_poll(db, actor, poll_id)
        typed = {"closes_on": closes_on, "closes_time": closes_time}
        if poll.may_edit:
            return _form(
                request,
                400,
                exc.message,
                poll_id=poll_id,
                question=question or "",
                background=background or "",
                options=[o for o in option or [] if o.strip()],
                **typed,
            )
        return render(
            request,
            "polls/closing.html",
            400,
            poll=poll,
            p=poll.summary,
            v=typed,
            error=exc.message,
        )
    return redirect(f"/polls/{poll_id}", done.message)


@router.post("/{poll_id}/publish")
def publish(
    request: Request,
    poll_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    back = f"/polls/{poll_id}"
    try:
        done = uc.publish_poll(db, cases.actor(request, user), poll_id)
    except NotFound:
        raise HTTPException(404) from None
    except UseCaseError as exc:
        db.rollback()
        return redirect(back, exc.message, "error")
    kick_outbox(background_tasks)
    return redirect(back, done.message)


@router.post("/{poll_id}/delete")
def delete(
    request: Request, poll_id: int, user: User = Depends(board), db: Session = Depends(get_db)
):
    back = f"/polls/{poll_id}"
    try:
        done = uc.delete_draft(db, cases.actor(request, user), poll_id)
    except NotFound:
        raise HTTPException(404) from None
    except UseCaseError as exc:
        db.rollback()
        return redirect(back, exc.message, "error")
    return redirect("/polls", done.message)


@router.get("/{poll_id}")
def show(
    request: Request,
    poll_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    try:
        poll = uc.get_poll(db, cases.actor(request, user), poll_id)
    except NotFound:
        raise HTTPException(404) from None
    return render(
        request,
        "polls/show.html",
        poll=poll,
        p=poll.summary,
        slices=pie(poll.results),
        owner=has_perm(user, Perm.POLLS_VOTE),
    )


@router.post("/{poll_id}/vote")
def vote(
    request: Request,
    poll_id: int,
    option: int = Form(0),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    back = f"/polls/{poll_id}"
    try:
        done = uc.vote(db, cases.actor(request, user), poll_id, option)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    except UseCaseError as exc:
        db.rollback()
        return redirect(back, exc.message, "error")
    return redirect(back, done.message)


@router.post("/{poll_id}/close")
def close(
    request: Request,
    poll_id: int,
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    return cases.run(
        f"/polls/{poll_id}", lambda: uc.close_poll(db, cases.actor(request, user), poll_id)
    )
