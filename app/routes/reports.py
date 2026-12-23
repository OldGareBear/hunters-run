"""The reports automations keep, on their own pages: work through each finding (make it a
todo or a duty, reject it with a reason, change its wording). See app/usecases/reports.py."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.services import duties as duty_service
from app.usecases import reports as rp
from app.usecases.base import NotAllowed, NotFound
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


@router.get("/{report_id}")
def show(
    request: Request, report_id: int, user: User = Depends(may_open), db: Session = Depends(get_db)
):
    try:
        report = rp.get_report(db, cases.actor(request, user), report_id)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    return render(request, "reports/show.html", r=report)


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
