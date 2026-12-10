from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.models import User, UserSession
from app.routes import cases
from app.security.auth import require_user
from app.security.passwords import hash_password, password_problems, verify_password
from app.services import access_tokens as token_service
from app.services import accounts
from app.usecases import access_tokens as tokens
from app.usecases import appearance, connected_apps
from app.usecases.base import UseCaseError
from app.web import public_url, redirect, render, safe_next

router = APIRouter(prefix="/account")


def _mcp_url(request: Request) -> str:
    """Where an MCP client connects: this community's own /mcp."""
    return public_url(request, "/mcp")


def _page(request: Request, db: Session, user: User, status: int = 200, **ctx):
    return render(
        request,
        "account/account.html",
        status,
        tokens=tokens.mine(db, cases.actor(request, user)),
        apps=connected_apps.mine(db, cases.actor(request, user)),
        lifetimes=token_service.LIFETIMES,
        mcp_url=_mcp_url(request),
        look=appearance.mine(cases.actor(request, user)),
        **ctx,
    )


@router.get("")
def account(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return _page(request, db, user)


@router.post("/tokens")
def create_token(
    request: Request,
    name: str = Form(""),
    days: int = Form(90),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    # The page itself shows the new token, once: it never goes into a cookie or a URL.
    try:
        made = tokens.create(db, cases.actor(request, user), name=name, days=days)
    except UseCaseError as exc:
        return _page(request, db, user, 400, errors=[exc.message])
    return _page(request, db, user, new_token=made)


@router.post("/tokens/{token_id}/revoke")
def revoke_token(
    request: Request,
    token_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    return cases.run("/account", lambda: tokens.revoke(db, cases.actor(request, user), token_id))


@router.post("/apps/{app_id}/disconnect")
def disconnect_app(
    request: Request,
    app_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    actor = cases.actor(request, user)
    return cases.run("/account", lambda: connected_apps.disconnect(db, actor, app_id))


@router.post("/profile")
def profile(
    request: Request,
    full_name: str = Form(""),
    announcements: str = Form(""),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    user = db.merge(user)
    user.full_name = full_name.strip()[:200]
    user.email_opt_out_announcements = announcements != "1"
    db.commit()
    return redirect("/account", "Saved.")


@router.post("/appearance")
def choose_appearance(
    request: Request,
    choice: str = Form("", alias="appearance"),
    next: str = Form(""),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    back = safe_next(next, "/account#appearance")
    return cases.run(back, lambda: appearance.choose(db, cases.actor(request, user), choice=choice))


@router.post("/password")
def change_password(
    request: Request,
    current: str = Form(...),
    new: str = Form(...),
    confirm: str = Form(...),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    user = db.merge(user)
    if not verify_password(user.password_hash, current):
        return _page(request, db, user, 400, errors=["Your current password isn't right."])
    problems = password_problems(new, user.email)
    if new != confirm:
        problems.append("The two new passwords don't match.")
    if problems:
        return _page(request, db, user, 400, errors=problems)
    user.password_hash = hash_password(new)
    accounts.void_resets(db, user)  # a reset link sent earlier no longer works
    # Sign out every other device.
    current_sess = request.state.session_obj
    for sess in db.scalars(select(UserSession).where(UserSession.user_id == user.id)):
        if current_sess is None or sess.id != current_sess.id:
            db.delete(sess)
    audit(db, "auth.password_changed", actor=user, request=request)
    db.commit()
    return redirect("/account", "Password changed. Other devices were signed out.")
