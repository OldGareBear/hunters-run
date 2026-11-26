"""Filling in the HOA's online forms: drafts people come back to, then submitting."""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.audit import audit
from app.config import get_settings
from app.db import get_db
from app.forms import display, visible_fields
from app.models import FormFile, FormSubmission, User
from app.permissions import Perm, has_perm
from app.security.auth import require_user
from app.services import forms as svc
from app.services.reservations import local
from app.web import kick_outbox, redirect, render

router = APIRouter(prefix="/forms")
# A file a browser shows inline; anything bigger is in the email.
MAX_DOWNLOAD = 4 * 1024 * 1024


def _may_fill(user: User) -> None:
    if not has_perm(user, Perm.FORMS_FILL):
        raise HTTPException(403)


def _sub(db: Session, user: User, sub_id: int) -> FormSubmission:
    sub = db.get(FormSubmission, sub_id)
    if sub is None or not svc.may_see(user, sub):
        raise HTTPException(404)
    return sub


@router.get("")
def index(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    if not (has_perm(user, Perm.FORMS_FILL) or has_perm(user, Perm.FORMS_MANAGE)):
        raise HTTPException(403)
    return render(
        request,
        "forms/index.html",
        forms=svc.available(db) if has_perm(user, Perm.FORMS_FILL) else [],
        mine=svc.drafts_and_submissions(db, user),
        reference=svc.reference,
    )


@router.post("/{slug}/start")
def start(
    slug: str,
    another: str = Form(""),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    _may_fill(user)
    form = svc.by_slug(db, slug)
    if form is None or not form.enabled:
        raise HTTPException(404)
    sub = svc.start(db, form, user, another=bool(another))
    db.commit()
    return redirect(f"/forms/s/{sub.id}")


@router.get("/{slug}/preview")
def preview(
    slug: str, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
):
    if not has_perm(user, Perm.FORMS_MANAGE):
        raise HTTPException(404)
    form = svc.by_slug(db, slug)
    if form is None:
        raise HTTPException(404)
    fields_ = svc.fields_of(form)
    answers = {f.key: "" for f in fields_}
    answers.update(svc._prefill(fields_, user))
    return render(
        request, "forms/fill.html", form=form, sub=None, fields=fields_, answers=answers,
        errors={}, files={}, accept=svc.ACCEPT, preview=True,
    )  # fmt: skip


def _fill_page(request, sub, *, errors=None, status_code=200, flash_issues=None):
    fields_ = svc.fields_of(sub.form)
    files: dict[str, list[FormFile]] = {}
    for f in sub.files:
        files.setdefault(f.field_key, []).append(f)
    return render(
        request, "forms/fill.html", status_code=status_code, form=sub.form, sub=sub,
        fields=fields_, answers=sub.answers or {}, errors=errors or {}, files=files,
        accept=svc.ACCEPT, preview=False, issues=flash_issues or [],
    )  # fmt: skip


@router.get("/s/{sub_id}")
def show(
    sub_id: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
):
    sub = _sub(db, user, sub_id)
    if sub.status == "draft":
        return _fill_page(request, sub)
    from app.forms import parse_fields

    fields_ = parse_fields(sub.fields or [])
    files: dict[str, list[FormFile]] = {}
    for f in sub.files:
        files.setdefault(f.field_key, []).append(f)
    return render(
        request, "forms/view.html", sub=sub, fields=visible_fields(fields_, sub.answers or {}),
        answers=sub.answers or {}, display=display, files=files, reference=svc.reference(sub),
        submitted=local(sub.submitted_at), max_download=MAX_DOWNLOAD,
    )  # fmt: skip


@router.post("/s/{sub_id}")
async def save(
    sub_id: int,
    request: Request,
    background: BackgroundTasks,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    sub = _sub(db, user, sub_id)
    if sub.user_id != user.id or sub.status != "draft":
        raise HTTPException(404)
    form_data = await request.form()
    action = str(form_data.get("action") or "save")
    uploads = []
    for key, value in form_data.multi_items():
        if isinstance(value, UploadFile) and value.filename:
            uploads.append((key, value.filename, await value.read()))
    if action.startswith("remove:"):
        try:
            svc.remove_file(db, sub, int(action.split(":", 1)[1]))
        except ValueError:
            pass
    issues = svc.save(db, sub, form_data, uploads)
    if action == "delete":
        db.delete(sub)
        db.commit()
        return redirect("/forms", "Draft deleted.")
    if action != "submit" or issues:
        db.commit()
        if issues:
            return _fill_page(request, sub, flash_issues=issues, status_code=400)
        return redirect(f"/forms/s/{sub.id}", "Saved. Come back any time to finish it.")
    try:
        errors = svc.submit(db, sub, user)
    except svc.FormsError as exc:
        db.commit()  # keep what they typed
        return _fill_page(request, sub, flash_issues=[str(exc)], status_code=400)
    if errors:
        db.commit()
        return _fill_page(request, sub, errors=errors, status_code=400)
    audit(db, "form.submitted", actor=user, target_type="form_submission", target_id=sub.id,
          request=request, form=sub.form.slug)  # fmt: skip
    db.commit()
    kick_outbox(background)
    return redirect(f"/forms/s/{sub.id}", f"Sent to {sub.sent_to}.")


@router.get("/s/{sub_id}/files/{file_id}")
def download(
    sub_id: int, file_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
):
    sub = _sub(db, user, sub_id)
    f = next((x for x in sub.files if x.id == file_id), None)
    if f is None:
        raise HTTPException(404)
    if f.size > MAX_DOWNLOAD:
        raise HTTPException(413, "This file is too big to open here; it's in the email.")
    return Response(
        f.data,
        media_type=f.content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{f.filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/s/{sub_id}/pdf")
def pdf(sub_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """The answers as a PDF (the files were sent with the email)."""
    sub = _sub(db, user, sub_id)
    if sub.status != "submitted":
        raise HTTPException(404)
    from app import forms_pdf  # PDF libraries load only when a PDF is made
    from app.forms import parse_fields

    body, _ = forms_pdf.build(
        hoa_name=get_settings().hoa_name,
        title=sub.title,
        reference=svc.reference(sub),
        submitted=local(sub.submitted_at).strftime("%B %-d, %Y at %-I:%M %p"),
        submitter=f"{sub.user.full_name or sub.user.email} ({sub.user.email})"
        if sub.user
        else "a former member",
        fields=parse_fields(sub.fields or []),
        answers=sub.answers or {},
        # listed by name; their contents went with the email
        files=[
            forms_pdf.Attached(f.field_key, f.filename, "application/octet-stream", b"")
            for f in sub.files
        ],
    )
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{svc.reference(sub)}.pdf"'},
    )
