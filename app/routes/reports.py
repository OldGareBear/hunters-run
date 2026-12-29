"""The reports automations keep, on their own pages: work through each finding (make it a
todo, add context, take it out with a reason, change its wording), or tell the report
what should change and have it rewritten. See app/usecases/reports.py."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.services import duties as duty_service
from app.usecases import reports as rp
from app.usecases.base import Done, NotAllowed, NotFound
from app.web import render

router = APIRouter(prefix="/reports")
may_open = require_perm(Perm.REPORTS)


@router.get("")
def index(request: Request, user: User = Depends(may_open), db: Session = Depends(get_db)):
    reports = rp.list_reports(db, cases.actor(request, user))
    return render(request, "reports/index.html", reports=reports)


@router.get("/notes")
def notes(request: Request, user: User = Depends(may_open), db: Session = Depends(get_db)):
    """What the board has told each automation: notes in force, and numbers called wrong."""
    views = rp.board_notes(db, cases.actor(request, user))
    return render(request, "reports/notes.html", automations=views)


@router.get("/{report_id}/print")
def printable(
    request: Request,
    report_id: int,
    version: int | None = None,
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    """A published version on its own page for paper: the browser prints it, or saves
    it as a PDF."""
    try:
        view = rp.get_printable(db, cases.actor(request, user), report_id, version)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    return render(request, "reports/print.html", v=view)


@router.get("/{report_id}")
def show(
    request: Request, report_id: int, user: User = Depends(may_open), db: Session = Depends(get_db)
):
    actor = cases.actor(request, user)
    newer = rp.current_id(db, report_id)
    if newer != report_id:
        return RedirectResponse(f"/reports/{newer}", status_code=303)
    try:
        if not rp.may_edit(db, actor, report_id):
            version = rp.get_published(db, actor, report_id)
            return render(request, "reports/published.html", v=version)
        report = rp.get_report(db, actor, report_id)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    response = render(request, "reports/show.html", r=report)
    # The page's microphone button types what's said into the box; nothing else listens.
    response.headers["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=()"
    return response


@router.post("/{report_id}/findings/{finding_id}")
def decide(
    request: Request,
    report_id: int,
    finding_id: int,
    action: str = Form(""),
    title: str = Form(""),
    details: str = Form(""),
    owner: str = Form(""),
    due: str = Form(""),
    repeat: str = Form(""),
    reason: str = Form(""),
    note: str = Form(""),
    until: str = Form(""),
    context: str = Form(""),
    remember: str = Form(""),
    remember_set: str = Form(""),
    back_to: str = Form(""),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    back = "/reports/notes" if back_to == "notes" else f"/reports/{report_id}#finding-{finding_id}"
    try:
        day = duty_service.parse_date(due) if due.strip() else None
        hold = duty_service.parse_date(until) if until.strip() else None
    except ValueError:
        raise HTTPException(400, "That isn't a date.") from None
    return cases.run(
        back,
        lambda: rp.decide(
            db,
            cases.actor(request, user),
            finding_id,
            action,
            title=title,
            details=details,
            owner=owner,
            due=day,
            repeat=repeat,
            reason=reason,
            note=note,
            until=hold,
            context=context,
            remember=remember == "1" if remember_set else True,
        ),  # fmt: skip
    )


@router.post("/{report_id}/editors")
def set_editors(
    request: Request,
    report_id: int,
    editors: list[str] = Form(default=[]),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    """Who besides its owner may see and edit it: the owner decides."""
    return cases.run(
        f"/reports/{report_id}#editors",
        lambda: rp.set_editors(db, cases.actor(request, user), report_id, editors),
    )


@router.post("/{report_id}/draft")
def update_draft(
    request: Request,
    report_id: int,
    action: str = Form("save"),
    text: str = Form(""),
    owner_note: str = Form(""),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    """Refresh the draft from the findings (action refresh, or force to replace changes
    made by hand), save its words, or save the owner's note."""
    actor = cases.actor(request, user)
    if action in ("refresh", "force"):
        call = lambda: rp.update_draft(  # noqa: E731
            db, actor, report_id, refresh=True, force=action == "force"
        )
    elif action == "note":
        call = lambda: rp.update_draft(db, actor, report_id, owner_note=owner_note, refresh=True)  # noqa: E731
    else:
        call = lambda: rp.update_draft(db, actor, report_id, text=text)  # noqa: E731
    return cases.run(f"/reports/{report_id}#draft", call)


@router.post("/{report_id}/publish")
def publish(
    request: Request, report_id: int, user: User = Depends(may_open), db: Session = Depends(get_db)
):
    return cases.run(
        f"/reports/{report_id}#draft",
        lambda: rp.publish(db, cases.actor(request, user), report_id),
    )


@router.post("/{report_id}/visibility")
def set_visibility(
    request: Request,
    report_id: int,
    visibility: str = Form(""),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    return cases.run(
        f"/reports/{report_id}#draft",
        lambda: rp.set_visibility(db, cases.actor(request, user), report_id, visibility),
    )


@router.post("/{report_id}/share")
def share(
    request: Request,
    report_id: int,
    group: str = Form(""),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    return cases.run(
        f"/reports/{report_id}#draft",
        lambda: rp.share(db, cases.actor(request, user), report_id, group),
    )


@router.post("/{report_id}/say")
def say(
    request: Request,
    report_id: int,
    text: str = Form(""),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    """Tell the report what should change; it's rewritten to answer. The answer shows
    in the conversation, so nothing is flashed."""

    def call() -> Done:
        rp.say(db, cases.actor(request, user), report_id, text)
        return Done("", report_id)

    return cases.run(f"/reports/{report_id}#talk", call)


@router.post("/{report_id}/undo")
def undo(
    request: Request, report_id: int, user: User = Depends(may_open), db: Session = Depends(get_db)
):
    """Undo the newest step taken on the report."""
    return cases.run(
        f"/reports/{report_id}#talk",
        lambda: rp.undo_turn(db, cases.actor(request, user), report_id),
    )


@router.post("/{report_id}/turns/{turn_id}/remember")
def remember(
    request: Request,
    report_id: int,
    turn_id: int,
    keep: str = Form(""),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    """Whether later reports learn from what was said: keep=yes, or no for this one only."""
    return cases.run(
        f"/reports/{report_id}#talk",
        lambda: rp.remember_turn(db, cases.actor(request, user), report_id, turn_id, keep == "yes"),
    )


@router.post("/{report_id}/rewrite")
def rewrite(
    request: Request, report_id: int, user: User = Depends(may_open), db: Session = Depends(get_db)
):
    """Write the report up again from the findings as they stand."""
    return cases.run(
        f"/reports/{report_id}#report",
        lambda: rp.rewrite(db, cases.actor(request, user), report_id),
    )
