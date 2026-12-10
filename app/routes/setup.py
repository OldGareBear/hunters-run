"""The Setup page: a new HOA's first questions, answered here or with Hunter."""

from __future__ import annotations

import json
import secrets
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.audit import audit
from app.background import run_later
from app.config import get_settings
from app.db import get_db
from app.models import Conversation, User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.services import billing
from app.services import chat as chat_service
from app.services import dropbox_connect as connect
from app.services import setup as svc
from app.stores import StoreError
from app.tenancy import require_community
from app.usecases import portal_look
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
        can_connect=connect.available(),
        pay_setup=billing.offered(billing.SETUP),
        billing_open=billing.offered(billing.PLAN) or billing.offered(billing.SETUP),
        dropbox=connect.pending(db),
        everything=svc.EVERYTHING,
        look=portal_look.top_bar_icon(cases.actor(request, user)),
    )


@router.post("/top-bar-icon")
def top_bar_icon(
    request: Request,
    icon: str = Form(""),
    user: User = Depends(admin),
    db: Session = Depends(get_db),
):
    return cases.run(
        "/setup#look",
        lambda: portal_look.set_top_bar_icon(db, cases.actor(request, user), name=icon),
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


# --- Connect your own Dropbox ---------------------------------------------------------


def _connection(db: Session):
    record = connect.pending(db)
    if record is None:
        raise HTTPException(404)
    return record


@router.post("/dropbox/connect")
def dropbox_start(request: Request, user: User = Depends(admin), db: Session = Depends(get_db)):
    if not connect.available():
        return redirect("/setup#documents", "Connecting Dropbox isn't available yet.", "error")
    url, nonce = connect.start(user, require_community(), get_settings().base_url)
    resp = RedirectResponse(url, status_code=303)
    resp.set_cookie(
        connect.NONCE_COOKIE,
        nonce,
        max_age=connect.STATE_MAX_AGE,
        httponly=True,
        secure=get_settings().session_cookie_secure,
        samesite="lax",
    )
    return resp


@router.get("/dropbox/finish")
def dropbox_finish(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    user: User = Depends(admin),
    db: Session = Depends(get_db),
):
    if error:
        return redirect("/setup#documents", "Dropbox wasn't connected.", "error")
    try:
        found = connect.read_state(state)
        nonce = request.cookies.get(connect.NONCE_COOKIE, "")
        if (
            found["c"] != require_community()
            or found["u"] != user.id
            or not nonce
            or not secrets.compare_digest(str(found["n"]), nonce)
        ):
            raise connect.ConnectError(
                "That link was for someone else. Press Connect Dropbox again."
            )
        token = connect.exchange(code, get_settings().base_url)
        name, namespace = connect.account(token)
    except connect.ConnectError as exc:
        return redirect("/setup#documents", str(exc), "error")
    record = connect.connect(db, user, token, name, namespace)
    audit(db, "setup.dropbox_connect", actor=user, target_type="store", target_id=record.id,
          request=request)  # fmt: skip
    db.commit()
    resp = redirect("/setup/dropbox", "Dropbox is connected. Now pick the folder we read.")
    resp.delete_cookie(connect.NONCE_COOKIE)
    return resp


@router.get("/dropbox")
def dropbox_folders(
    request: Request, path: str = "/", user: User = Depends(admin), db: Session = Depends(get_db)
):
    record = _connection(db)
    path = connect.clean_path(path)
    try:
        here = connect.folders(record, path)
    except StoreError as exc:
        return render(request, "setup/dropbox.html", record=record, path=path, folders=[],
                      error=str(exc), audiences={})  # fmt: skip
    roles = {}
    if record.enabled and connect.clean_path(record.config.get("root", "/")) == path:
        raw = json.loads(record.config.get("folder_roles") or "{}")
        roles = {n: ("everyone" if "homeowner" in r else "board") for n, r in raw.items()}
    parent = path.rsplit("/", 1)[0] or "/"
    return render(request, "setup/dropbox.html", record=record, path=path, parent=parent,
                  folders=here, audiences=roles, error="")  # fmt: skip


@router.post("/dropbox")
async def dropbox_choose(
    request: Request,
    background: BackgroundTasks,
    user: User = Depends(admin),
    db: Session = Depends(get_db),
):
    record = _connection(db)
    form = await request.form()
    root = connect.clean_path(str(form.get("root", "/")))
    names = [str(n) for n in form.getlist("folder")]
    picked = {n: str(form.get(f"audience-{i}", "")) for i, n in enumerate(names)}
    try:
        connect.choose(db, record, root, picked, form.get("can_add") == "1")
    except connect.ConnectError as exc:
        return redirect(f"/setup/dropbox?path={quote(root)}", str(exc), "error")
    have = svc.answers(db).get("documents")
    if have is None or not have.answer:
        svc.save(db, user, "documents", f"In Dropbox, in {root}.")
    audit(db, "setup.dropbox_folders", actor=user, target_type="store", target_id=record.id,
          request=request)  # fmt: skip
    db.commit()
    from app.routes.documents import _run_sync

    run_later(background, "dropbox-sync", _run_sync, actor_id=user.id)
    return redirect(
        "/documents", "We're reading your Dropbox now. Documents show up as they're read."
    )


@router.post("/dropbox/disconnect")
def dropbox_disconnect(
    request: Request, user: User = Depends(admin), db: Session = Depends(get_db)
):
    record = _connection(db)
    record.enabled = False
    audit(db, "setup.dropbox_disconnect", actor=user, target_type="store", target_id=record.id,
          request=request)  # fmt: skip
    db.commit()
    return redirect("/setup#documents", "Dropbox is disconnected. We no longer read it.")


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
