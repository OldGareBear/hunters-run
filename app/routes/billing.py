"""The Billing page: an HOA's monthly plan and setup-help payment, paid on Stripe's page."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.audit import audit
from app.config import base_settings, get_settings
from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.security.auth import require_perm
from app.services import billing as svc
from app.web import redirect, render

router = APIRouter(prefix="/billing")
admin = require_perm(Perm.SETUP_MANAGE)


def _open() -> None:
    if not (svc.offered(svc.PLAN) or svc.offered(svc.SETUP)):
        raise HTTPException(404)


@router.get("")
def index(
    request: Request, paid: str = "", user: User = Depends(admin), db: Session = Depends(get_db)
):
    _open()
    row = svc.account(db)
    return render(
        request,
        "billing/index.html",
        row=row,
        status=svc.status_words(row),
        is_paid=svc.is_paid(db),
        plan=svc.offered(svc.PLAN),
        setup=svc.offered(svc.SETUP),
        test_mode=svc.test_mode(),
        back_from=paid if paid in (svc.PLAN, svc.SETUP) else "",
        plan_words=base_settings().stripe_plan_words,
        setup_words=base_settings().stripe_setup_words,
    )


def _go(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


@router.post("/{kind}")
def pay(request: Request, kind: str, user: User = Depends(admin), db: Session = Depends(get_db)):
    _open()
    if kind not in (svc.PLAN, svc.SETUP):
        raise HTTPException(404)
    try:
        url = svc.checkout(db, user, kind, get_settings().base_url)
    except svc.BillingError as exc:
        return redirect("/billing", str(exc), "error")
    audit(db, f"billing.checkout_{kind}", actor=user, request=request)
    db.commit()
    return _go(url)


@router.post("/manage/open")
def manage(request: Request, user: User = Depends(admin), db: Session = Depends(get_db)):
    _open()
    try:
        url = svc.manage(db, get_settings().base_url)
    except svc.BillingError as exc:
        return redirect("/billing", str(exc), "error")
    return _go(url)
