"""Online forms: building them, people's drafts, and submitting.

Submitting checks the answers, keeps a copy of the fields as they were, builds the
finished PDF (app.forms_pdf) and emails it, with any files that couldn't go inside it,
to the form's recipients (and management's addresses, if the form says so). The person
gets a copy too, unless the form turns that off.

Files are kept in the database with their submission. A request through the hosting
can carry about 10 MB, so one file may be up to 8 MB and a submission's files 15 MB in
all, which also keeps the email under Gmail's 25 MB limit.
"""

from __future__ import annotations

import mimetypes
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.email.outbox import enqueue
from app.forms import (
    SLUG_RE,
    Field,
    FormError,
    FormSpec,
    clean,
    parse_fields,
    parse_form,
    problems,
    visible_fields,
)
from app.models import Form, FormFile, FormSubmission, User
from app.permissions import Perm, has_perm
from app.services.reservations import local

MAX_FILE = 8 * 1024 * 1024
MAX_TOTAL = 15 * 1024 * 1024
ALLOWED = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
}
ACCEPT = ",".join(ALLOWED)


class FormsError(ValueError):
    pass


# --- Forms ---------------------------------------------------------------------------


def spec(form: Form) -> FormSpec:
    return FormSpec(
        title=form.title,
        description=form.description,
        fields=parse_fields(form.fields or []),
        recipients=list(form.recipients or []),
        notify_management=form.notify_management,
        copy_submitter=form.copy_submitter,
    )


def fields_of(form: Form) -> list[Field]:
    return parse_fields(form.fields or [])


def available(db: Session) -> list[Form]:
    return list(db.scalars(select(Form).where(Form.enabled.is_(True)).order_by(Form.title)))


def all_forms(db: Session) -> list[Form]:
    return list(db.scalars(select(Form).order_by(Form.title)))


def by_slug(db: Session, slug: str) -> Form | None:
    return db.scalar(select(Form).where(Form.slug == slug))


def create(db: Session, *, slug: str, data: dict) -> Form:
    """A new form, turned off, from the import format."""
    slug = slug.strip().lower()
    if not SLUG_RE.match(slug):
        raise FormsError("Use lower-case letters, digits and dashes for the short name.")
    if by_slug(db, slug):
        raise FormsError(f"There's already a form called {slug!r}.")
    try:
        parsed = parse_form(data)
    except FormError as exc:
        raise FormsError(str(exc)) from exc
    form = Form(slug=slug, enabled=False)
    _apply(form, parsed)
    db.add(form)
    db.flush()
    return form


def _apply(form: Form, parsed: FormSpec) -> None:
    form.title = parsed.title
    form.description = parsed.description
    form.fields = [f.to_json() for f in parsed.fields]
    form.recipients = parsed.recipients
    form.notify_management = parsed.notify_management
    form.copy_submitter = parsed.copy_submitter


def replace(db: Session, form: Form, data: dict) -> None:
    try:
        parsed = parse_form(data)
    except FormError as exc:
        raise FormsError(str(exc)) from exc
    _apply(form, parsed)
    if form.enabled:
        check_ready(db, form)


def recipients(db: Session, form: Form) -> list[str]:
    out = list(form.recipients or [])
    if form.notify_management:
        from app.services.escalation import management_recipients

        out += [a for a in management_recipients(db) if a.lower() not in {x.lower() for x in out}]
    return out


def check_ready(db: Session, form: Form) -> None:
    if not fields_of(form):
        raise FormsError("Add at least one field before turning the form on.")
    if not recipients(db, form):
        raise FormsError("Add someone to send submissions to before turning the form on.")


def set_enabled(db: Session, form: Form, enabled: bool) -> None:
    if enabled:
        check_ready(db, form)
    form.enabled = enabled


def edit_fields(form: Form, change) -> None:
    """Apply `change(list of field dicts)` and check the result."""
    fields_ = [dict(f) for f in form.fields or []]
    change(fields_)
    try:
        parsed = parse_fields(fields_)
    except FormError as exc:
        raise FormsError(str(exc)) from exc
    form.fields = [f.to_json() for f in parsed]


# --- Drafts and submissions -----------------------------------------------------------


def reference(sub: FormSubmission) -> str:
    return f"{sub.form.slug.upper()}-{sub.id}"


def may_see(user: User, sub: FormSubmission) -> bool:
    if sub.user_id == user.id:
        return True
    return sub.status == "submitted" and has_perm(user, Perm.FORMS_MANAGE)


def drafts_and_submissions(db: Session, user: User) -> list[FormSubmission]:
    return list(
        db.scalars(
            select(FormSubmission)
            .where(FormSubmission.user_id == user.id)
            .order_by(FormSubmission.updated_at.desc())
        )
    )


def submitted(db: Session, form: Form | None = None) -> list[FormSubmission]:
    q = select(FormSubmission).where(FormSubmission.status == "submitted")
    if form is not None:
        q = q.where(FormSubmission.form_id == form.id)
    return list(db.scalars(q.order_by(FormSubmission.submitted_at.desc())))


def _prefill(fields_: list[Field], user: User) -> dict:
    values = {"name": user.full_name, "email": user.email, "unit": user.unit}
    return {f.key: values[f.prefill] for f in fields_ if f.prefill and values.get(f.prefill)}


def start(db: Session, form: Form, user: User, *, another: bool = False) -> FormSubmission:
    """The person's open draft of this form, or a new one."""
    if not another:
        draft = db.scalar(
            select(FormSubmission)
            .where(
                FormSubmission.form_id == form.id,
                FormSubmission.user_id == user.id,
                FormSubmission.status == "draft",
            )
            .order_by(FormSubmission.updated_at.desc())
        )
        if draft:
            return draft
    sub = FormSubmission(
        form=form, user_id=user.id, status="draft", answers=_prefill(fields_of(form), user)
    )
    db.add(sub)
    db.flush()
    return sub


def _content_type(filename: str) -> str | None:
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return ALLOWED.get(ext)


def save(
    db: Session, sub: FormSubmission, form_data, uploads: list[tuple[str, str, bytes]]
) -> list[str]:
    """Save a draft's answers and new files. `uploads` are (field key, filename, bytes).
    Returns problems with the files (the answers are saved either way)."""
    if sub.status != "draft":
        raise FormsError("This form has already been submitted.")
    fields_ = fields_of(sub.form)
    sub.answers = clean(fields_, form_data)
    sub.updated_at = utcnow()
    file_fields = {f.key: f for f in fields_ if f.type == "file"}
    total = sum(f.size for f in sub.files)
    issues = []
    for key, filename, data in uploads:
        f = file_fields.get(key)
        if f is None or not data:
            continue
        name = (filename or "file").replace("/", "_").replace("\\", "_")[-200:]
        ctype = _content_type(name) or mimetypes.guess_type(name)[0]
        if _content_type(name) is None:
            issues.append(f"{name}: attach a PDF, a picture or a Word file.")
            continue
        if len(data) > MAX_FILE:
            issues.append(f"{name} is over 8 MB. Try a smaller copy or a PDF.")
            continue
        if not f.multiple:
            for old in [x for x in sub.files if x.field_key == key]:
                total -= old.size
                sub.files.remove(old)
        if total + len(data) > MAX_TOTAL:
            issues.append(f"{name}: a form's files can be 15 MB in all.")
            continue
        sub.files.append(
            FormFile(field_key=key, filename=name, content_type=ctype, size=len(data), data=data)
        )
        total += len(data)
    db.flush()
    return issues


def remove_file(db: Session, sub: FormSubmission, file_id: int) -> None:
    if sub.status != "draft":
        raise FormsError("This form has already been submitted.")
    for f in list(sub.files):
        if f.id == file_id:
            sub.files.remove(f)
    db.flush()


def submit(db: Session, sub: FormSubmission, user: User, now: datetime | None = None) -> dict:
    """Submit a saved draft. Returns the problems by field, or {} once it's sent."""
    if sub.status != "draft":
        raise FormsError("This form has already been submitted.")
    form = sub.form
    if not form.enabled:
        raise FormsError("This form isn't taking submissions right now.")
    fields_ = fields_of(form)
    counts: dict[str, int] = {}
    for f in sub.files:
        counts[f.field_key] = counts.get(f.field_key, 0) + 1
    errors = problems(fields_, sub.answers or {}, counts)
    if errors:
        return errors
    to = recipients(db, form)
    if not to:
        raise FormsError("This form has nobody to send submissions to yet. Tell the board.")

    from app import forms_pdf  # PDF libraries load only when a PDF is made

    s = get_settings()
    now = now or utcnow()
    sub.status = "submitted"
    sub.submitted_at = now
    sub.fields = [f.to_json() for f in fields_]
    sub.title = form.title
    sub.sent_to = ", ".join(to)
    when = local(now).strftime("%B %-d, %Y at %-I:%M %p")
    shown = {f.key for f in visible_fields(fields_, sub.answers or {})}
    files = [
        forms_pdf.Attached(f.field_key, f.filename, f.content_type, f.data)
        for f in sub.files
        if f.field_key in shown
    ]
    submitter = user.full_name or user.email
    pdf, separate = forms_pdf.build(
        hoa_name=s.hoa_name,
        title=form.title,
        reference=reference(sub),
        submitted=when,
        submitter=f"{submitter} ({user.email})",
        fields=fields_,
        answers=sub.answers or {},
        files=files,
    )
    filename = f"{reference(sub)} {form.title}.pdf".replace("/", "-")
    attachments = [(filename, "application/pdf", pdf)] + [
        (a.filename, a.content_type, a.data) for a in separate
    ]
    ctx = {
        "submitter": submitter,
        "submitter_email": user.email,
        "unit": user.unit,
        "form_title": form.title,
        "reference": reference(sub),
        "extra_files": len(separate),
        "link": f"{s.base_url.rstrip('/')}/forms/s/{sub.id}",
    }
    enqueue(
        db,
        to=", ".join(to),
        subject=f"{form.title} from {submitter} ({reference(sub)})",
        template="form_submitted",
        kind="form",
        reply_to=user.email,
        attachments=attachments,
        **ctx,
    )
    if form.copy_submitter:
        enqueue(
            db,
            to=user.email,
            subject=f"Your {form.title} form ({reference(sub)})",
            template="form_copy",
            kind="form",
            attachments=attachments,
            sent_to=", ".join(to),
            **ctx,
        )
    db.flush()
    return {}
