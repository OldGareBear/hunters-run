"""Admin page for a community's board offices and who holds them."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.models import BoardOffice, User
from app.permissions import Perm
from app.security.auth import require_perm
from app.services import offices as svc
from app.web import redirect, render

router = APIRouter(prefix="/admin/offices")
manage = require_perm(Perm.USERS_MANAGE)


def _get(db: Session, office_id: int) -> BoardOffice:
    office = db.get(BoardOffice, office_id)
    if office is None:
        raise HTTPException(404)
    return office


@router.get("")
def index(request: Request, user: User = Depends(manage), db: Session = Depends(get_db)):
    rows = svc.offices(db)
    db.commit()  # keeps the usual five, if they were just set up
    return render(request, "admin/offices.html", offices=rows, people=svc.holders(db))


@router.post("")
def add(
    request: Request,
    name: str = Form(""),
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    try:
        office = svc.add(db, name)
    except svc.OfficeError as exc:
        return redirect("/admin/offices", str(exc), "error")
    audit(db, "office.added", actor=user, target_type="office", target_id=office.id,
          request=request, name=office.name)  # fmt: skip
    db.commit()
    return redirect("/admin/offices", f"Added {office.name}.")


@router.post("/{office_id}")
def update(
    request: Request,
    office_id: int,
    name: str = Form(""),
    holders: list[int] = Form(default=[]),
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    office = _get(db, office_id)
    before = office.name
    try:
        svc.rename(db, office, name)
        added, removed = svc.set_holders(db, office, set(holders))
    except svc.OfficeError as exc:
        db.rollback()
        return redirect("/admin/offices", str(exc), "error")
    audit(
        db,
        "office.updated",
        actor=user,
        target_type="office",
        target_id=office.id,
        request=request,
        before=before,
        after=office.name,
        added=[u.email for u in added],
        removed=[u.email for u in removed],
    )
    db.commit()
    return redirect("/admin/offices", f"Saved {office.name}.")


@router.post("/{office_id}/remove")
def remove(
    request: Request,
    office_id: int,
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    office = _get(db, office_id)
    name = office.name
    try:
        duties = svc.remove(db, office)
    except svc.OfficeError as exc:
        return redirect("/admin/offices", str(exc), "error")
    audit(db, "office.removed", actor=user, target_type="office", target_id=office_id,
          request=request, name=name, duties=[d.id for d in duties])  # fmt: skip
    db.commit()
    note = f" {len(duties)} duties assigned to it now go to the board." if duties else ""
    return redirect("/admin/offices", f"Removed {name}.{note}")
