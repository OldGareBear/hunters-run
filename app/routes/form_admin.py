"""Building forms: fields, who gets submissions, import and export, and the submissions."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.forms import CHOICE_TYPES, FIELD_TYPES, FormError, parse_recipients
from app.models import Form as FormRow
from app.models import FormSubmission, User
from app.permissions import Perm
from app.security.auth import require_perm
from app.services import forms as svc
from app.web import redirect, render

router = APIRouter(prefix="/admin/forms")
manage = require_perm(Perm.FORMS_MANAGE)

TYPE_LABELS = {
    "section": "Heading and text",
    "text": "Short answer",
    "textarea": "Long answer",
    "email": "Email address",
    "phone": "Phone number",
    "date": "Date",
    "number": "Number",
    "select": "Drop-down",
    "radio": "Pick one",
    "checkboxes": "Pick any",
    "checkbox": "One box to tick",
    "file": "File upload",
    "signature": "Typed signature",
}
assert set(TYPE_LABELS) == set(FIELD_TYPES)


def _form(db: Session, form_id: int) -> FormRow:
    form = db.get(FormRow, form_id)
    if form is None:
        raise HTTPException(404)
    return form


def _back(form: FormRow, msg: str, kind: str = "ok"):
    return redirect(f"/admin/forms/{form.id}", msg, kind)


@router.get("")
def index(request: Request, user: User = Depends(manage), db: Session = Depends(get_db)):
    counts = dict(
        db.execute(
            select(FormSubmission.form_id, func.count())
            .where(FormSubmission.status == "submitted")
            .group_by(FormSubmission.form_id)
        ).all()
    )
    return render(
        request, "admin/forms.html", forms=svc.all_forms(db), counts=counts,
        recent=svc.submitted(db)[:20], reference=svc.reference,
    )  # fmt: skip


@router.post("")
def create(
    request: Request,
    slug: str = Form(...),
    title: str = Form(""),
    data: str = Form(""),
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    try:
        payload = json.loads(data) if data.strip() else {"title": title, "fields": []}
        if not isinstance(payload, dict):
            raise svc.FormsError("Paste a JSON object, like the one Export gives.")
        if title.strip():
            payload["title"] = title.strip()
        form = svc.create(db, slug=slug, data=payload)
    except json.JSONDecodeError:
        return redirect("/admin/forms", "That isn't valid JSON.", "error")
    except svc.FormsError as exc:
        return redirect("/admin/forms", str(exc), "error")
    audit(db, "form.created", actor=user, target_type="form", target_id=form.id,
          request=request, slug=form.slug, imported=bool(data.strip()))  # fmt: skip
    db.commit()
    return _back(form, "Form created. It's off until you turn it on.")


@router.get("/{form_id}")
def edit(
    form_id: int, request: Request, user: User = Depends(manage), db: Session = Depends(get_db)
):
    form = _form(db, form_id)
    return render(
        request, "admin/form_edit.html", form=form, fields=svc.fields_of(form),
        type_labels=TYPE_LABELS, choice_types=CHOICE_TYPES,
        json_text=json.dumps(svc.spec(form).to_json(), indent=2),
        submissions=svc.submitted(db, form), reference=svc.reference,
        management=svc.recipients(db, form) if form.notify_management else [],
    )  # fmt: skip


@router.post("/{form_id}/settings")
def settings(
    form_id: int,
    request: Request,
    title: str = Form(...),
    description: str = Form(""),
    recipients: str = Form(""),
    notify_management: str = Form(""),
    copy_submitter: str = Form(""),
    enabled: str = Form(""),
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    form = _form(db, form_id)
    try:
        form.recipients = parse_recipients(recipients)
    except FormError as exc:
        return _back(form, str(exc), "error")
    form.title = title.strip()[:200] or form.title
    form.description = description.strip()
    form.notify_management = bool(notify_management)
    form.copy_submitter = bool(copy_submitter)
    try:
        svc.set_enabled(db, form, bool(enabled))
    except svc.FormsError as exc:
        db.rollback()
        return _back(form, str(exc), "error")
    audit(db, "form.settings_changed", actor=user, target_type="form", target_id=form.id,
          request=request, enabled=form.enabled, recipients=form.recipients,
          notify_management=form.notify_management)  # fmt: skip
    db.commit()
    return _back(form, "Saved.")


def _field_from(form_data) -> dict:
    get = lambda k: str(form_data.get(k) or "").strip()  # noqa: E731
    ftype = get("type") or "text"
    label = get("label")
    key = (
        get("key")
        or "_".join(p for p in "".join(c if c.isalnum() else " " for c in label.lower()).split())[
            :40
        ]
    )
    if key and not key[0].isalpha():
        key = "f_" + key
    out: dict = {"key": key, "type": ftype, "label": label}
    if get("help"):
        out["help"] = get("help")
    if get("required") and ftype != "section":
        out["required"] = True
    if ftype in CHOICE_TYPES:
        out["options"] = [o.strip() for o in get("options").splitlines() if o.strip()]
    if get("show_if_field"):
        out["show_if"] = {"field": get("show_if_field"), "value": get("show_if_value")}
    if get("prefill"):
        out["prefill"] = get("prefill")
    if get("multiple") and ftype == "file":
        out["multiple"] = True
    return out


@router.post("/{form_id}/fields")
async def add_field(
    form_id: int, request: Request, user: User = Depends(manage), db: Session = Depends(get_db)
):
    form = _form(db, form_id)
    new = _field_from(await request.form())
    try:
        svc.edit_fields(form, lambda fields: fields.append(new))
    except svc.FormsError as exc:
        return _back(form, str(exc), "error")
    db.commit()
    return _back(form, f"Added {new['label']}.")


@router.post("/{form_id}/fields/{key}")
async def change_field(
    form_id: int,
    key: str,
    request: Request,
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    form = _form(db, form_id)
    data = await request.form()
    action = str(data.get("action") or "save")

    def change(fields: list[dict]) -> None:
        i = next((n for n, f in enumerate(fields) if f.get("key") == key), None)
        if i is None:
            raise svc.FormsError("That field isn't on the form any more.")
        if action == "delete":
            fields.pop(i)
        elif action in ("up", "down"):
            j = i - 1 if action == "up" else i + 1
            if 0 <= j < len(fields):
                fields[i], fields[j] = fields[j], fields[i]
        else:
            updated = _field_from(data)
            updated["key"] = key  # answers in drafts are saved under it
            fields[i] = updated

    try:
        svc.edit_fields(form, change)
    except svc.FormsError as exc:
        return _back(form, str(exc), "error")
    db.commit()
    return _back(form, "Field removed." if action == "delete" else "Saved.")


@router.post("/{form_id}/json")
def replace_json(
    form_id: int,
    request: Request,
    data: str = Form(...),
    user: User = Depends(manage),
    db: Session = Depends(get_db),
):
    form = _form(db, form_id)
    try:
        svc.replace(db, form, json.loads(data))
    except json.JSONDecodeError:
        return _back(form, "That isn't valid JSON.", "error")
    except svc.FormsError as exc:
        db.rollback()
        return _back(form, str(exc), "error")
    audit(db, "form.replaced", actor=user, target_type="form", target_id=form.id, request=request)
    db.commit()
    return _back(form, "Saved.")


@router.get("/{form_id}/export")
def export(form_id: int, user: User = Depends(manage), db: Session = Depends(get_db)):
    form = _form(db, form_id)
    return Response(
        json.dumps(svc.spec(form).to_json(), indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{form.slug}.json"'},
    )


@router.post("/{form_id}/delete")
def delete(
    form_id: int, request: Request, user: User = Depends(manage), db: Session = Depends(get_db)
):
    form = _form(db, form_id)
    used = db.scalar(select(func.count()).where(FormSubmission.form_id == form.id))
    if used:
        return _back(form, "People have used this form, so it can only be turned off.", "error")
    audit(db, "form.deleted", actor=user, target_type="form", target_id=form.id,
          request=request, slug=form.slug)  # fmt: skip
    db.delete(form)
    db.commit()
    return redirect("/admin/forms", "Form deleted.")
