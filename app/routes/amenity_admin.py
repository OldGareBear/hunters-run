"""Admin pages for a community's amenities and their booking rules."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.amenities import Rules
from app.audit import audit
from app.db import get_db
from app.models import Amenity, User
from app.permissions import Perm
from app.security.auth import require_perm
from app.services import amenity_config as cfg
from app.web import redirect, render

router = APIRouter(prefix="/admin/amenities")
configure = require_perm(Perm.AMENITIES_CONFIGURE)

# The edit form's rule fields, in order: (name, label, help).
RULE_FIELDS = [
    ("open", "Opens", "Local time, like 07:00"),
    ("close", "Closes", "Local time, like 21:00 (24:00 is midnight)"),
    ("slot_minutes", "Booking grid (minutes)", "Bookings start and end on this grid"),
    ("min_minutes", "Shortest booking (minutes)", ""),
    ("max_minutes", "Longest booking (minutes)", ""),
    ("book_ahead_days", "Book up to (days ahead)", "0 means today only"),
    ("min_notice_minutes", "Least notice (minutes)", "For example 20160 for two weeks"),
    ("max_upcoming", "Upcoming bookings per household", "Blank for no limit"),
    ("max_per_day", "Bookings per household per day", "Blank for no limit"),
    ("max_per_week", "Bookings per household per week", "Monday to Sunday; blank for no limit"),
    ("gap_minutes", "Gap between a household's bookings (minutes)", "0 allows back-to-back"),
    ("late_cancel_minutes", "Late cancellation (minutes)", "Cancelling this late still counts"),
]  # fmt: skip
FLAGS = [
    ("requires_approval", "Management approves each request"),
    ("ask_purpose", "Ask what the booking is for"),
]


def _row(db: Session, amenity_id: int) -> Amenity:
    row = db.get(Amenity, amenity_id)  # scoped to the current community like every query
    if row is None:
        raise HTTPException(404)
    return row


def _form_values(row: Amenity) -> dict:
    rules = Rules(**(row.rules or {}))
    values = {name: getattr(rules, name) for name, *_ in RULE_FIELDS + FLAGS}
    return values | {
        "label": row.label,
        "description": row.description,
        "notes": "\n".join(row.notes or []),
        "spaces": "\n".join(f"{s['slug']}: {s['name']}" for s in row.spaces or []),
        "enabled": row.enabled,
    }


@router.get("")
def index(request: Request, user: User = Depends(configure), db: Session = Depends(get_db)):
    rows = list(db.scalars(select(Amenity).order_by(Amenity.position, Amenity.id)))
    return render(request, "admin/amenities.html", rows=rows)


@router.post("")
def add(
    request: Request,
    key: str = Form(...),
    label: str = Form(""),
    user: User = Depends(configure),
    db: Session = Depends(get_db),
):
    try:
        row = cfg.create(db, key=key, label=label)
    except cfg.AmenityError as exc:
        return redirect("/admin/amenities", str(exc), "error")
    audit(db, "amenity.added", actor=user, target_type="amenity", target_id=row.id,
          request=request, key=row.key)  # fmt: skip
    db.commit()
    cfg.clear_cache()
    return redirect(f"/admin/amenities/{row.id}", "Added. Set its rules, then turn it on.")


@router.get("/export")
def export(user: User = Depends(configure), db: Session = Depends(get_db)):
    body = json.dumps(cfg.export(db), indent=2)
    return Response(
        body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="amenities.json"'},
    )


@router.post("/import")
def import_json(
    request: Request,
    data: str = Form(...),
    user: User = Depends(configure),
    db: Session = Depends(get_db),
):
    try:
        added, replaced = cfg.import_data(db, json.loads(data))
    except ValueError as exc:  # bad JSON or AmenityError
        db.rollback()
        msg = str(exc) if isinstance(exc, cfg.AmenityError) else "That isn't valid JSON."
        return redirect("/admin/amenities", msg, "error")
    audit(db, "amenity.imported", actor=user, target_type="amenity", request=request,
          added=added, replaced=replaced)  # fmt: skip
    db.commit()
    cfg.clear_cache()
    parts = [
        f"added {', '.join(added)}" if added else "",
        f"replaced {', '.join(replaced)}" if replaced else "",
    ]
    return redirect("/admin/amenities", "Imported: " + "; ".join(p for p in parts if p) + ".")


@router.get("/{amenity_id}")
def edit(
    amenity_id: int,
    request: Request,
    user: User = Depends(configure),
    db: Session = Depends(get_db),
):
    row = _row(db, amenity_id)
    return render(
        request, "admin/amenity_edit.html", row=row, values=_form_values(row),
        rule_fields=RULE_FIELDS, flags=FLAGS,
    )  # fmt: skip


@router.post("/{amenity_id}")
async def save(
    amenity_id: int,
    request: Request,
    user: User = Depends(configure),
    db: Session = Depends(get_db),
):
    row = _row(db, amenity_id)
    form = await request.form()
    try:
        changed = cfg.update_from_form(db, row, form)
    except cfg.AmenityError as exc:
        db.rollback()
        values = {k: form.get(k, "") for k in form.keys()}
        values["enabled"] = form.get("enabled") in ("1", "on", "true")
        for name, _ in FLAGS:
            values[name] = form.get(name) in ("1", "on", "true")
        row = _row(db, amenity_id)
        return render(
            request, "admin/amenity_edit.html", status_code=400, row=row, values=values,
            rule_fields=RULE_FIELDS, flags=FLAGS, error=str(exc),
        )  # fmt: skip
    if changed:
        audit(db, "amenity.changed", actor=user, target_type="amenity", target_id=row.id,
              request=request, key=row.key, changed=changed)  # fmt: skip
    db.commit()
    cfg.clear_cache()
    return redirect("/admin/amenities", f"Saved {row.label}." if changed else "Nothing changed.")


@router.post("/{amenity_id}/move")
def move(
    amenity_id: int,
    step: int = Form(...),
    user: User = Depends(configure),
    db: Session = Depends(get_db),
):
    cfg.move(db, _row(db, amenity_id), -1 if step < 0 else 1)
    db.commit()
    cfg.clear_cache()
    return redirect("/admin/amenities")
