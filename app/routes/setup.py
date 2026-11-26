"""The Setup page: a new HOA's first questions, answered here or with Hunter."""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.models import Conversation, User
from app.permissions import Perm
from app.security.auth import require_perm
from app.services import chat as chat_service
from app.services import setup as svc
from app.web import kick_outbox, redirect, render

router = APIRouter(prefix="/setup")
admin = require_perm(Perm.SETUP_MANAGE)
HUNTER_OPENER = "Help me set up our HOA's portal."


@router.get("")
def index(request: Request, user: User = Depends(admin), db: Session = Depends(get_db)):
    have = svc.answers(db)
    return render(
        request,
        "setup/index.html",
        steps=svc.STEPS,
        have=have,
        answered=sum(1 for s in svc.STEPS if s.key in have and have[s.key].answer),
        finished=svc.is_finished(db),
        help_offered=svc.help_offered(),
        can_keep=svc.can_keep_with_us(),
        kept=svc.portal_store(db) is not None,
        everything=svc.EVERYTHING,
    )


def _step(key: str) -> svc.Step:
    step = svc.BY_KEY.get(key)
    if step is None:
        raise HTTPException(404)
    return step


@router.post("/finish")
def finish(
    request: Request,
    done: str = Form("1"),
    user: User = Depends(admin),
    db: Session = Depends(get_db),
):
    svc.finish(db, user, done == "1")
    audit(db, "setup.finish" if done == "1" else "setup.reopen", actor=user, request=request)
    db.commit()
    if done == "1":
        return redirect("/chat", "Setup is finished. You can change any answer on the Setup page.")
    return redirect("/setup", "Setup is open again.")


@router.post("/documents/keep")
def keep_documents_here(
    request: Request, user: User = Depends(admin), db: Session = Depends(get_db)
):
    if not svc.can_keep_with_us():
        return redirect("/setup#documents", "Keeping documents here isn't available yet.", "error")
    record = svc.keep_with_us(db, user)
    audit(db, "setup.keep_documents", actor=user, target_type="store", target_id=record.id,
          request=request)  # fmt: skip
    db.commit()
    return redirect("/documents/add", "Your Board, Homeowners and Archive folders are ready.")


@router.post("/hunter")
def with_hunter(
    request: Request,
    user: User = Depends(require_perm(Perm.CHAT)),
    _: User = Depends(admin),
    db: Session = Depends(get_db),
):
    conv = Conversation(user_id=user.id)
    db.add(conv)
    db.flush()
    try:
        chat_service.ask(db, user, conv, HUNTER_OPENER)
    except chat_service.LimitReached as exc:
        db.rollback()
        return redirect("/setup", str(exc), "error")
    return redirect(f"/chat/{conv.id}#latest")


@router.post("/{key}")
def save(
    request: Request,
    key: str,
    answer: str = Form(""),
    user: User = Depends(admin),
    db: Session = Depends(get_db),
):
    step = _step(key)
    svc.save(db, user, step.key, answer)
    audit(db, "setup.answer", actor=user, target_type="setup", target_id=step.key, request=request)
    db.commit()
    return redirect(f"/setup#{step.key}", f"Saved: {step.title}.")


@router.post("/{key}/help")
def ask_for_help(
    request: Request,
    key: str,
    background: BackgroundTasks,
    note: str = Form(""),
    user: User = Depends(admin),
    db: Session = Depends(get_db),
):
    if key != svc.EVERYTHING:
        _step(key)
    try:
        svc.request_help(db, user, key, note)
    except LookupError:
        return redirect("/setup", "Help with setup isn't offered here yet.", "error")
    audit(db, "setup.help", actor=user, target_type="setup", target_id=key, request=request)
    db.commit()
    kick_outbox(background)
    return redirect(
        f"/setup#{key}", f"We've got your request. We'll reply to {user.email} by email."
    )
