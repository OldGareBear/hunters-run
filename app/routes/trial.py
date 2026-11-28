"""A new HOA's free month: the notice its administrators see, and the keep button."""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.audit import audit
from app.config import get_settings
from app.db import get_db, session_factory
from app.models import User
from app.permissions import Perm, has_perm
from app.security.auth import require_perm
from app.services import billing
from app.services import trial as svc
from app.tenancy import current_community_id
from app.web import kick_outbox, redirect, safe_next, templates

router = APIRouter(prefix="/free-month")
admin = require_perm(Perm.SETUP_MANAGE)


def free_month(user: User | None) -> svc.Trial | None:
    """The free month, for an administrator of an HOA that has one and hasn't paid."""
    if user is None or not has_perm(user, Perm.SETUP_MANAGE) or current_community_id() is None:
        return None
    with session_factory()() as db:
        trial = svc.state(db)
    if trial is None or trial.paid:
        return None
    return trial


templates.env.globals.update(free_month=free_month, free_month_can_ask=svc.can_ask)


@router.post("/keep")
def keep(
    request: Request,
    background: BackgroundTasks,
    next: str = Form("/"),
    user: User = Depends(admin),
    db: Session = Depends(get_db),
):
    back = safe_next(next)
    if billing.offered(billing.PLAN):
        try:
            url = billing.checkout(db, user, billing.PLAN, get_settings().base_url)
        except billing.BillingError as exc:
            return redirect(back, str(exc), "error")
        audit(db, "billing.checkout_plan", actor=user, request=request)
        db.commit()
        return RedirectResponse(url, status_code=303)
    if not svc.ask_to_keep(db, user):
        return redirect(back, "That didn't go through. Try again in a minute.", "error")
    audit(db, "trial.keep", actor=user, request=request)
    db.commit()
    kick_outbox(background)
    return redirect(back, f"Thanks. We'll be in touch at {user.email} about keeping your portal.")
