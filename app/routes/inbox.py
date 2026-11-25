"""The inbox people cc: the emails the portal kept from it, for board and management, and
each thread's place in Hunter (app/services/email_index.py)."""

from __future__ import annotations

import re
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db, utcnow
from app.models import InboundEmail, User
from app.permissions import Perm, has_perm
from app.security.auth import require_perm
from app.services import email_index, inbound_email
from app.web import redirect, render

router = APIRouter(prefix="/inbox")
reader = require_perm(Perm.INBOX_VIEW)
sharer = require_perm(Perm.INBOX_SHARE)
_KEY = re.compile(r"^[0-9a-f]{64}$")


@router.get("")
def index(request: Request, user: User = Depends(reader), db: Session = Depends(get_db)):
    since = utcnow() - timedelta(days=get_settings().inbox_retention_days)
    return render(
        request,
        "inbox/list.html",
        emails=inbound_email.recent(db, user.role, since, members_only=False),
        state=inbound_email.last_state(db),
    )


@router.get("/{email_id:int}")
def show(
    request: Request, email_id: int, user: User = Depends(reader), db: Session = Depends(get_db)
):
    email = db.get(InboundEmail, email_id)
    if email is None or not inbound_email.may_see(user, email):
        raise HTTPException(404)
    return render(request, "inbox/show.html", email=email)


def _thread(db: Session, user: User, key: str) -> list[InboundEmail]:
    if not _KEY.match(key):
        raise HTTPException(404)
    rows = [e for e in email_index.messages(db, key) if inbound_email.may_see(user, e)]
    if not rows:
        raise HTTPException(404)
    return rows


@router.get("/threads/{key}")
def thread(request: Request, key: str, user: User = Depends(reader), db: Session = Depends(get_db)):
    rows = _thread(db, user, key)
    docs = email_index.thread_documents(db, key)
    may_share = has_perm(user, Perm.INBOX_SHARE)
    return render(
        request,
        "inbox/thread.html",
        key=key,
        emails=rows,
        doc=next((d for d in docs if d.source_id.startswith("thread:")), None),
        attachments=[d for d in docs if d.source_id.startswith("att:")],
        may_share=may_share,
        residents=email_index.RESIDENTS,
    )


@router.post("/threads/{key}/share")
def share(
    request: Request,
    key: str,
    with_residents: str = Form(""),
    user: User = Depends(sharer),
    db: Session = Depends(get_db),
):
    _thread(db, user, key)
    residents = with_residents == "1"
    if email_index.share(db, key, user, residents=residents) is None:
        return redirect(f"/inbox/threads/{key}", "This thread isn't in Hunter yet.", "error")
    db.commit()
    message = (
        "Shared with residents: Hunter can quote it to anyone, and it's on the Documents page."
        if residents
        else "Board only again."
    )
    return redirect(f"/inbox/threads/{key}", message)


@router.post("/threads/{key}/remove")
def remove(request: Request, key: str, user: User = Depends(sharer), db: Session = Depends(get_db)):
    _thread(db, user, key)
    if email_index.remove(db, key, user) is None:
        return redirect(f"/inbox/threads/{key}", "This thread isn't in Hunter yet.", "error")
    db.commit()
    return redirect(f"/inbox/threads/{key}", "Taken out of Hunter and the Documents page.")
