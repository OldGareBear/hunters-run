"""The community calendar: everyone signed in sees it; the board and management keep it."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.models import Event, User
from app.permissions import Perm, has_perm
from app.security.auth import require_perm, require_user
from app.services import events as svc
from app.web import redirect, render

router = APIRouter(prefix="/calendar")
manager = require_perm(Perm.EVENTS_MANAGE)


def _get(db: Session, event_id: int) -> Event:
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(404)
    return event


@router.get("")
def index(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    today = svc.local_today()
    may_manage = has_perm(user, Perm.EVENTS_MANAGE)
    events = sorted(db.scalars(select(Event)), key=lambda e: e.title.lower()) if may_manage else []
    return render(
        request,
        "events/calendar.html",
        today=today,
        upcoming=svc.upcoming(db, today),
        events=events,
        may_manage=may_manage,
        may_see_board=has_perm(user, Perm.BOARD_CALENDAR),
        kinds=svc.KINDS,
        time_label=svc.time_label,
        repeat_label=svc.repeat_label,
    )


@router.get("/{event_id}.ics")
def ics(
    request: Request,
    event_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    event = _get(db, event_id)
    body = svc.ics(event, host=request.url.hostname or "portal")
    return Response(
        body,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="event-{event.id}.ics"'},
    )


def _form(
    request: Request,
    event: Event | None,
    status: int = 200,
    error: str = "",
    errors: list[str] | None = None,
    **values,
):
    if event is not None and not values:
        values = {
            "title": event.title,
            "kind": event.kind,
            "details": event.details,
            "location": event.location,
            "online_link": event.online_link,
            "starts_on": event.starts_on.isoformat(),
            "start_time": event.start_time.strftime("%H:%M"),
            "end_time": event.end_time.strftime("%H:%M") if event.end_time else "",
            "repeat": event.repeat,
            "repeat_until": event.repeat_until.isoformat() if event.repeat_until else "",
        }
    return render(
        request,
        "events/form.html",
        status,
        error=error,
        errors=errors,
        event=event,
        v=values,
        kinds=svc.KINDS,
        repeats=svc.REPEATS,
        repeat_label=svc.repeat_label,
    )


@router.get("/new")
def new(request: Request, preset: str = "special_event", user: User = Depends(manager)):
    return _form(request, None, **svc.PRESETS.get(preset, svc.PRESETS["special_event"]))


FIELDS = (
    "title",
    "kind",
    "details",
    "location",
    "online_link",
    "starts_on",
    "start_time",
    "end_time",
    "repeat",
    "repeat_until",
)


@router.post("")
def create(
    request: Request,
    title: str = Form(""),
    kind: str = Form("special_event"),
    details: str = Form(""),
    location: str = Form(""),
    online_link: str = Form(""),
    starts_on: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    repeat: str = Form("none"),
    repeat_until: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    given = locals()
    values = {k: given[k] for k in FIELDS}
    try:
        fields = svc.parse_fields(**values)
    except svc.EventError as exc:
        return _form(request, None, 400, errors=exc.errors, **values)
    event = svc.save(db, fields, by=user)
    audit(db, "event.added", actor=user, target_type="event", target_id=event.id,
          request=request, title=event.title)  # fmt: skip
    db.commit()
    return redirect("/calendar", f"Added {event.title} to the calendar.")


@router.get("/{event_id}")
def edit(
    request: Request,
    event_id: int,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    return _form(request, _get(db, event_id))


@router.post("/{event_id}")
def update(
    request: Request,
    event_id: int,
    title: str = Form(""),
    kind: str = Form("special_event"),
    details: str = Form(""),
    location: str = Form(""),
    online_link: str = Form(""),
    starts_on: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    repeat: str = Form("none"),
    repeat_until: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    event = _get(db, event_id)
    given = locals()
    values = {k: given[k] for k in FIELDS}
    try:
        fields = svc.parse_fields(**values)
    except svc.EventError as exc:
        return _form(request, event, 400, errors=exc.errors, **values)
    svc.save(db, fields, by=user, event=event)
    audit(db, "event.updated", actor=user, target_type="event", target_id=event.id,
          request=request, title=event.title)  # fmt: skip
    db.commit()
    return redirect("/calendar", f"Saved {event.title}.")


@router.post("/{event_id}/remove")
def remove(
    request: Request,
    event_id: int,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    event = _get(db, event_id)
    title = event.title
    db.delete(event)
    audit(db, "event.removed", actor=user, target_type="event", target_id=event_id,
          request=request, title=title)  # fmt: skip
    db.commit()
    return redirect("/calendar", f"Removed {title} from the calendar.")


def _day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400) from None


@router.post("/{event_id}/skip")
def skip(
    request: Request,
    event_id: int,
    day: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    event = _get(db, event_id)
    when = _day(day)
    try:
        svc.skip(event, when)
    except svc.EventError as exc:
        return redirect("/calendar", str(exc), "error")
    audit(db, "event.date_called_off", actor=user, target_type="event", target_id=event.id,
          request=request, day=when.isoformat())  # fmt: skip
    db.commit()
    return redirect("/calendar", f"Called off {event.title} on {when.strftime('%b')} {when.day}.")


@router.post("/{event_id}/unskip")
def unskip(
    request: Request,
    event_id: int,
    day: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    event = _get(db, event_id)
    when = _day(day)
    svc.unskip(event, when)
    audit(db, "event.date_restored", actor=user, target_type="event", target_id=event.id,
          request=request, day=when.isoformat())  # fmt: skip
    db.commit()
    return redirect(
        f"/calendar/{event.id}", f"{event.title} is back on for {when.strftime('%b')} {when.day}."
    )
