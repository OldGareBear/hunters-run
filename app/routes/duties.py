"""The duty calendar: recurring board and management duties, read by whichever automations
the board has on."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.models import Duty, DutySuggestion, User
from app.permissions import Perm, has_perm
from app.routes import cases
from app.security.auth import require_perm
from app.services import action_items, duty_steps, email_index, suggestion_checks
from app.services import duties as duty_service
from app.services import duty_suggestions as suggestions
from app.services import offices as office_service
from app.usecases import automations as automation_cases
from app.usecases import duty_steps as step_cases
from app.usecases import head_starts as head_start_cases
from app.usecases import runway as runway_cases
from app.web import path_for, redirect, render

router = APIRouter(prefix="/duties")
manager = require_perm(Perm.DUTIES_MANAGE)


def _done(request: Request, url: str, message: str, undo: dict | None = None):
    """Where a button on the Duties page lands. The page's script sends its buttons with
    X-Requested-With: fetch and updates the row in place, so it gets the message alone,
    and an Undo button to show beside it if there is one; without the script, the page
    reloads at the section it came from."""
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"message": message, **({"undo": undo} if undo else {})})
    return redirect(url, message)


def _get(db: Session, duty_id: int) -> Duty:
    duty = db.get(Duty, duty_id)
    if duty is None:
        raise HTTPException(404)
    return duty


def _all(db: Session) -> list[Duty]:
    """Every duty by title, each followed by its steps in the order they come due."""
    rows = list(db.scalars(select(Duty)))
    out: list[Duty] = []
    for d in sorted((d for d in rows if d.parent_id is None), key=lambda d: d.title.lower()):
        out.append(d)
        out += duty_steps.ordered_steps(d)
    return out


def _step_label(days: int | None) -> str:
    """ "30 days before the deadline of" (the parent's title follows on the page)."""
    if not days:
        return "On the deadline of"
    return duty_steps.offset_label(days) + " the deadline of"


def _index(request: Request, db: Session, user: User, status: int = 200, **ctx):
    today = duty_service.local_today()
    duties = _all(db)
    done = duty_service.marked(db)
    waiting = suggestions.open_for(db, user)
    email_ids = [i for x in waiting for i in x.email_ids or []]
    names = {u.email: u.full_name for u in action_items.people(db).values() if u.full_name}
    names.update(office_service.labels(db))
    return render(
        request,
        "duties/list.html",
        status,
        today=today,
        upcoming=duty_service.upcoming(db, today),
        duties=duties,
        next_due={d.id: duty_service.next_due(d, today, done.get(d.id)) for d in duties},
        recently_done=duty_service.recently_done(db),
        suggestions=[x for x in waiting if not suggestions.is_action_item(x)],
        action_items=[x for x in waiting if suggestions.is_action_item(x)],
        withdrawn=[
            x for x in suggestion_checks.recently_withdrawn(db) if suggestions.may_see(user, x, db)
        ],
        names=names,
        email_docs=email_index.readable_thread_documents(db, user, email_ids),
        reads_duties=automation_cases.reading_duties(db, cases.actor(request, user)),
        owner_label=duty_service.owner_label,
        repeat_label=duty_service.repeat_label,
        step_label=_step_label,
        **ctx,
    )


@router.get("")
def index(request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    return _index(request, db, user)


@router.post("/upload")
def upload(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    data = file.file.read(duty_service.MAX_XLSX_BYTES + 1)
    try:
        parsed = duty_service.parse_upload(file.filename or "", data)
    except duty_service.DutyError as exc:
        return _index(request, db, user, 400, error=str(exc), errors=exc.errors)
    added, updated = duty_service.import_rows(db, parsed.rows, by=user)
    audit(
        db,
        "duties.uploaded",
        actor=user,
        request=request,
        added=added,
        updated=updated,
        calendar=parsed.grid,
    )
    db.commit()
    message = f"Uploaded: {added} added, {updated} updated."
    if parsed.grid and added:
        message += " The weekly review works out who should act on each one."
    if parsed.warnings:
        message += " " + " ".join(parsed.warnings[:5])
        if len(parsed.warnings) > 5:
            message += f" ({len(parsed.warnings) - 5} more dates like that.)"
    return redirect("/duties", message)


@router.get("/duties.csv")
def export(user: User = Depends(manager), db: Session = Depends(get_db)):
    body = duty_service.to_csv(_all(db))
    return Response(
        body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="duties.csv"'},
    )


@router.get("/template.csv")
def template(user: User = Depends(manager)):
    return Response(
        duty_service.template_csv(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="duties-template.csv"'},
    )


def _form(
    request: Request,
    db: Session,
    duty: Duty | None,
    status: int = 200,
    suggestion: DutySuggestion | None = None,
    deadline: date | None = None,
    **values,
):
    if duty is not None and not values:
        values = {
            "title": duty.title,
            "details": duty.details,
            "owners": "; ".join(duty.owners),
            "first_due": duty.first_due.isoformat(),
            "repeat": duty.repeat,
            "hard_deadline": "yes" if duty.hard_deadline else "",
        }
    return render(
        request,
        "duties/form.html",
        status,
        duty=duty,
        suggestion=suggestion,
        repeats=list(duty_service.REPEATS),
        repeat_label=duty_service.repeat_label,
        assignees=duty_service.assignee_choices(db),
        owner_label=duty_service.owner_label,
        steps=duty_steps.ordered_steps(duty) if duty is not None else [],
        linkable=duty_steps.linkable(db, duty) if duty is not None and not duty.is_step else [],
        offset_label=duty_steps.offset_label,
        **_head_start(request, db, duty, deadline),
        v=values,
        error=values.pop("error", None),
    )


def _head_start(
    request: Request, db: Session, duty: Duty | None, deadline: date | None = None
) -> dict:
    """What the duty's page shows of Hunter's head start (board members only)."""
    user = getattr(request.state, "user", None)  # set by require_user
    if duty is None or user is None or not has_perm(user, Perm.HEAD_STARTS):
        return {}
    actor = cases.actor(request, user)
    return {
        "helper": head_start_cases.help_for(db, actor, duty.id),
        "runway": runway_cases.runway(db, actor, duty.id, deadline),
        "dollars_of": lambda micros: f"${micros / 1_000_000:,.2f}",
    }


def _suggestion(db: Session, user: User, suggestion_id: int | str | None) -> DutySuggestion | None:
    """An open suggestion this person may see, or None."""
    try:
        row = db.get(DutySuggestion, int(suggestion_id)) if suggestion_id else None
    except (TypeError, ValueError):
        return None
    if row is None or row.status != "open" or not suggestions.may_see(user, row, db):
        return None
    return row


@router.get("/new")
def new(
    request: Request,
    suggestion: int | None = None,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    row = _suggestion(db, user, suggestion)
    if row is not None:
        return _form(request, db, None, suggestion=row, **suggestions.form_values(row))
    return _form(request, db, None)


@router.post("/suggestions/look")
def look_for_missing(
    request: Request, user: User = Depends(manager), db: Session = Depends(get_db)
):
    found = suggestions.look(db)
    audit(db, "duty_suggestions.looked", actor=user, request=request, added=len(found.added),
          mode=found.mode)  # fmt: skip
    db.commit()
    return redirect("/duties#suggestions", found.message)


@router.post("/suggestions/minutes")
def read_minutes(request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    found = action_items.read_minutes(db)
    audit(db, "action_items.read", actor=user, request=request, read=found.read,
          added=len(found.added))  # fmt: skip
    db.commit()
    message = found.message
    if found.added:  # check the new ones against newer records before anyone sees them
        checked = suggestion_checks.check(db, limit=len(found.added))
        if checked.withdrawn:
            n = len(checked.withdrawn)
            message += f" {n} already look{'s' if n == 1 else ''} done, under Taken off the list."
    return redirect("/duties#action-items", message)


@router.post("/suggestions/{suggestion_id}/restore")
def restore_suggestion(
    request: Request,
    suggestion_id: int,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    """Put back a suggestion a check took off the list; checks leave it alone after."""
    row = db.get(DutySuggestion, suggestion_id)
    if row is None or row.status != "withdrawn" or not suggestions.may_see(user, row, db):
        raise HTTPException(404)
    note = row.review_note
    suggestion_checks.put_back(row, user)
    audit(db, "duty_suggestion.restored", actor=user, target_type="duty_suggestion",
          target_id=row.id, request=request, note=note[:300])  # fmt: skip
    db.commit()
    anchor = "action-items" if suggestions.is_action_item(row) else "suggestions"
    return _done(request, f"/duties#{anchor}", "Put back. Later checks will leave it alone.")


@router.post("/suggestions/{suggestion_id}/add")
def add_as_is(
    request: Request,
    suggestion_id: int,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    """Add a suggestion to the calendar as it stands; "Edit and add" opens the form."""
    row = _suggestion(db, user, suggestion_id)
    if row is None:
        raise HTTPException(404)
    return _save(request, db, user, None, suggestions.form_values(row), row,
                 done=("/duties#action-items", "Added to the calendar."))  # fmt: skip


@router.post("/suggestions/{suggestion_id}/done")
def done_already(
    request: Request,
    suggestion_id: int,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    """It was handled already: on the calendar as a one-time duty, marked done."""
    row = _suggestion(db, user, suggestion_id)
    if row is None:
        raise HTTPException(404)
    try:
        duty = suggestions.add_as_done(db, row, by=user, today=duty_service.local_today())
    except duty_service.DutyError as exc:
        raise HTTPException(400, str(exc)) from None
    audit(db, "duty_suggestion.done", actor=user, target_type="duty_suggestion",
          target_id=row.id, request=request, duty=duty.id)  # fmt: skip
    db.commit()
    anchor = "action-items" if suggestions.is_action_item(row) else "suggestions"
    return _done(request, f"/duties#{anchor}", "Marked done. It won't come up again.")


@router.post("/suggestions/{suggestion_id}/dismiss")
def dismiss(
    request: Request,
    suggestion_id: int,
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    row = _suggestion(db, user, suggestion_id)
    if row is None:
        raise HTTPException(404)
    suggestions.decide(db, row, user, duty=None)
    audit(db, "duty_suggestion.dismissed", actor=user, target_type="duty_suggestion",
          target_id=row.id, request=request)  # fmt: skip
    db.commit()
    if suggestions.is_action_item(row):
        return _done(request, "/duties#action-items", "Rejected. It won't be suggested again.")
    return _done(request, "/duties#suggestions", "Dismissed. It won't be suggested again.")


@router.get("/{duty_id}")
def edit(
    request: Request,
    duty_id: int,
    due: str = "",
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    """The duty's page; `due` picks an earlier occurrence of its job for the runway."""
    try:
        deadline = date.fromisoformat(due) if due else None
    except ValueError:
        deadline = None
    return _form(request, db, _get(db, duty_id), deadline=deadline)


def _save(
    request: Request,
    db: Session,
    user: User,
    duty: Duty | None,
    values: dict,
    suggestion: DutySuggestion | None = None,
    done: tuple[str, str] = ("/duties", "Saved."),
):
    try:
        fields = duty_service.parse_fields(**values)
        saved = duty_service.save(db, fields, by=user, duty=duty)
    except (ValueError, duty_service.DutyError) as exc:
        msg = str(exc)
        return _form(
            request, db, duty, 400, suggestion=suggestion, error=msg[:1].upper() + msg[1:], **values
        )
    db.flush()
    if suggestion is not None:
        suggestions.decide(db, suggestion, user, duty=saved)
    audit(
        db,
        "duty.updated" if duty else "duty.created",
        actor=user,
        target_type="duty",
        target_id=saved.id,
        request=request,
    )
    db.commit()
    return _done(request, *done)


@router.post("")
def create(
    request: Request,
    title: str = Form(""),
    details: str = Form(""),
    owners: str = Form(""),
    first_due: str = Form(""),
    repeat: str = Form("none"),
    hard_deadline: str = Form(""),
    suggestion_id: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    values = dict(
        title=title,
        details=details,
        owners=owners,
        first_due=first_due,
        repeat=repeat,
        hard_deadline=hard_deadline,
    )
    return _save(request, db, user, None, values, _suggestion(db, user, suggestion_id))


@router.post("/{duty_id}")
def update(
    request: Request,
    duty_id: int,
    title: str = Form(""),
    details: str = Form(""),
    owners: str = Form(""),
    first_due: str = Form(""),
    repeat: str = Form("none"),
    hard_deadline: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    values = dict(
        title=title,
        details=details,
        owners=owners,
        first_due=first_due,
        repeat=repeat,
        hard_deadline=hard_deadline,
    )
    return _save(request, db, user, _get(db, duty_id), values)


def _due(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, "That isn't a date.") from None


@router.post("/{duty_id}/done")
def mark_done(
    request: Request,
    duty_id: int,
    due: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    """Mark one due date of a duty done, early or late. The weekly review leaves it out,
    and a repeating duty's next date comes up as usual."""
    duty, day = _get(db, duty_id), _due(due)
    try:
        duty_service.mark_done(db, duty, day, by=user, today=duty_service.local_today())
    except duty_service.DutyError as exc:
        raise HTTPException(400, str(exc)) from None
    audit(db, "duty.done", actor=user, target_type="duty", target_id=duty.id,
          request=request, due=day.isoformat())  # fmt: skip
    db.commit()
    nxt = duty_service.next_due(duty, duty_service.local_today(),
                                duty_service.marked(db).get(duty.id))  # fmt: skip
    message = f"Marked done for {day:%b} {day.day}."
    if duty.repeat != "none" and nxt:
        message += f" Next due {nxt:%b} {nxt.day}, {nxt.year}."
    return _done(request, "/duties#done", message,
                 undo={"action": path_for(request, f"/duties/{duty.id}/not-done"),
                       "label": "Undo"})  # fmt: skip


@router.post("/{duty_id}/not-done")
def mark_not_done(
    request: Request,
    duty_id: int,
    due: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    duty, day = _get(db, duty_id), _due(due)
    if duty_service.mark_not_done(db, duty, day):
        audit(db, "duty.not_done", actor=user, target_type="duty", target_id=duty.id,
              request=request, due=day.isoformat())  # fmt: skip
        db.commit()
    overdue = day < duty_service.local_today()
    message = f"{day:%b} {day.day} is back on the calendar" + (", overdue." if overdue else ".")
    return _done(request, "/duties", message)


@router.post("/{duty_id}/delete")
def delete(
    request: Request,
    duty_id: int,
    back: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    """Delete a duty with its steps, or one step. A step deleted from its own page or its
    duty's lands back on its duty's page; anything deleted from the list, on the list."""
    duty = _get(db, duty_id)
    if duty.parent_id and back != "list":
        back = f"/duties/{duty.parent_id}#steps"
    else:
        back = "/duties"
    return cases.run(back, lambda: step_cases.delete_duty(db, cases.actor(request, user), duty_id))


# --- Steps ----------------------------------------------------------------------------


@router.post("/{duty_id}/steps")
def add_step(
    request: Request,
    duty_id: int,
    title: str = Form(""),
    days: int = Form(0),
    when: str = Form("before"),
    hard_deadline: str = Form(""),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    """Add a step dated from this duty's deadline."""
    return cases.run(f"/duties/{duty_id}#steps", lambda: step_cases.add_step(
        db, cases.actor(request, user), duty_id, title=title, days=days, when=when,
        hard_deadline=duty_service.parse_hard(hard_deadline)))  # fmt: skip


@router.post("/{duty_id}/steps/link")
def link_step(
    request: Request,
    duty_id: int,
    step_id: int = Form(...),
    user: User = Depends(manager),
    db: Session = Depends(get_db),
):
    """Make another duty on the calendar a step of this one."""
    return cases.run(
        f"/duties/{duty_id}#steps",
        lambda: step_cases.link_step(db, cases.actor(request, user), duty_id, step_id),
    )


@router.post("/{duty_id}/unlink")
def unlink_step(
    request: Request, duty_id: int, user: User = Depends(manager), db: Session = Depends(get_db)
):
    """Make a step a duty of its own again."""
    return cases.run(
        f"/duties/{duty_id}",
        lambda: step_cases.unlink_step(db, cases.actor(request, user), duty_id),
    )
