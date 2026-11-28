"""The terms pages and the one-time "I agree" step (app/services/terms.py)."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.models import User
from app.security.auth import current_user_optional
from app.services import terms
from app.web import redirect, render, safe_next

router = APIRouter()

TITLES = {"terms": "Terms of Service", "privacy": "Privacy Policy"}


def legal_page(request: Request, page: str, layout: str, **ctx):
    """A terms page inside either the HOA's layout or the platform's."""
    if not terms.on():
        raise HTTPException(404)
    return render(request, "legal/page.html", layout=layout, page=page, title=TITLES[page], **ctx)


@router.get("/terms")
def terms_page(request: Request, user: User | None = Depends(current_user_optional)):
    return legal_page(request, "terms", "base.html")


@router.get("/privacy")
def privacy_page(request: Request, user: User | None = Depends(current_user_optional)):
    return legal_page(request, "privacy", "base.html")


@router.get("/agree")
def agree_form(
    request: Request, next: str = "/", user: User | None = Depends(current_user_optional)
):
    if user is None:
        return redirect(f"/login?next={quote(safe_next(next))}")
    if not terms.needed(user):
        return redirect(safe_next(next))
    return render(
        request, "legal/agree.html", next=safe_next(next), updated=bool(user.terms_version)
    )


@router.post("/agree")
def agree(
    request: Request,
    next: str = Form("/"),
    agree: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user_optional),
):
    if user is None:
        return redirect("/login")
    if not terms.needed(user):
        return redirect(safe_next(next))
    if not agree:
        return render(
            request,
            "legal/agree.html",
            400,
            next=safe_next(next),
            updated=bool(user.terms_version),
            errors=["Tick the box to agree, or sign out."],
        )
    terms.record(user)
    audit(
        db,
        "user.terms_accepted",
        actor=user,
        target_type="user",
        target_id=user.id,
        request=request,
        version=user.terms_version,
    )
    db.commit()
    return redirect(safe_next(next))
