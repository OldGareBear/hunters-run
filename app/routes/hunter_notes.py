"""Notes for Hunter: the board and management write what Hunter should always know."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.models import HunterNote, User
from app.permissions import Perm
from app.security.auth import require_perm
from app.services import hunter_notes as svc
from app.web import redirect, render

router = APIRouter(prefix="/hunter-notes")
manager = require_perm(Perm.HUNTER_NOTES_MANAGE)


def _get(db: Session, note_id: int) -> HunterNote:
    note = db.get(HunterNote, note_id)
    if note is None:
        raise HTTPException(404)
    return note


@router.get("")
def index(request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    today = svc.local_today()
    notes = list(db.scalars(select(HunterNote).order_by(HunterNote.updated_at.desc())))
    return render(
        request,
        "hunter_notes/index.html",
        on=[n for n in notes if svc.is_active(n, today)],
        ended=[n for n in notes if not svc.is_active(n, today)],
        audiences=svc.AUDIENCES,
    )


def _form(
    request: Request,
    note: HunterNote | None,
    status: int = 200,
    error: str = "",
    errors: list[str] | None = None,
    **values,
):
    if note is not None and not values:
        values = {
            "title": note.title,
            "body": note.body,
            "audience": note.audience,
            "ends_on": note.ends_on.isoformat() if note.ends_on else "",
        }
    return render(
        request,
        "hunter_notes/form.html",
        status,
        error=error,
        errors=errors,
        note=note,
        v=values,
        audiences=svc.AUDIENCES,
        max_body=svc.MAX_BODY,
    )


@router.get("/new")
def new(request: Request, user: User = Depends(manager)):
    return _form(request, None, audience="everyone")


@router.post("")
def create(
    request: Request,
    title: str = Form(""),
    body: str = Form(""),
    audience: str = Form("everyone"),
    ends_on: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    values = {"title": title, "body": body, "audience": audience, "ends_on": ends_on}
    try:
        fields = svc.parse_fields(**values)
    except svc.NoteError as exc:
        return _form(request, None, 400, errors=exc.errors, **values)
    note = svc.save(db, fields, by=user)
    audit(db, "hunter_note.added", actor=user, target_type="hunter_note", target_id=note.id,
          request=request, title=note.title)  # fmt: skip
    db.commit()
    return redirect("/hunter-notes", f"Hunter now knows: {note.title}.")


@router.get("/{note_id}")
def edit(request: Request, note_id: int, user: User = Depends(manager), db=Depends(get_db)):
    return _form(request, _get(db, note_id))


@router.post("/{note_id}")
def update(
    request: Request,
    note_id: int,
    title: str = Form(""),
    body: str = Form(""),
    audience: str = Form("everyone"),
    ends_on: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    note = _get(db, note_id)
    values = {"title": title, "body": body, "audience": audience, "ends_on": ends_on}
    try:
        fields = svc.parse_fields(**values)
    except svc.NoteError as exc:
        return _form(request, note, 400, errors=exc.errors, **values)
    svc.save(db, fields, by=user, note=note)
    audit(db, "hunter_note.updated", actor=user, target_type="hunter_note", target_id=note.id,
          request=request, title=note.title)  # fmt: skip
    db.commit()
    return redirect("/hunter-notes", f"Saved {note.title}.")


@router.post("/{note_id}/remove")
def remove(request: Request, note_id: int, user: User = Depends(manager), db=Depends(get_db)):
    note = _get(db, note_id)
    title = note.title
    db.delete(note)
    audit(db, "hunter_note.removed", actor=user, target_type="hunter_note", target_id=note_id,
          request=request, title=title)  # fmt: skip
    db.commit()
    return redirect("/hunter-notes", f"Removed {title}. Hunter no longer uses it.")
