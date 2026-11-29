"""New HOAs ask for access at the platform's address; the owner approves each one.

While SIGNUP_BY_REQUEST is on (the default), /start shows a request form instead of the
sign-up form. Each request is kept (access_requests) with where the person came from
(utm_* parameters and the referring site, for measuring ads), and emailed to
SIGNUP_NOTIFY_EMAILS with a private link. That link opens the request, where the owner
presses Approve, which emails the person the usual sign-up link (app/platform.py
start_signup), or Decline, which sends nothing. The free month starts when they follow
the link and create their portal. A second private link in each email lists every request.

The private links are signed with SECRET_KEY and last LINK_DAYS days; anyone holding one
can approve, so they go only to the owner.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from urllib.parse import urlencode, urlparse

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import base_settings
from app.db import utcnow
from app.email.providers import EmailSendError
from app.models import AccessRequest

log = logging.getLogger(__name__)

LINK_DAYS = 30
PER_EMAIL_PER_DAY = 3
PER_IP_PER_DAY = 5
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "gclid")
MANAGED = {
    "self": "We manage it ourselves",
    "company": "A management company",
    "unsure": "Not sure",
}
HEARD = {
    "search": "Searching online",
    "ad": "An ad",
    "reddit": "Reddit",
    "facebook": "A Facebook group",
    "someone": "Someone told me",
    "other": "Somewhere else",
}


class AccessError(Exception):
    pass


def by_request() -> bool:
    return base_settings().signup_by_request


# --- Where they came from --------------------------------------------------------------


SOURCE_KEYS = (*UTM_KEYS, "referrer")


def source_from(params, referrer: str = "") -> dict[str, str]:
    """The utm_* parameters (and Google's click id) worth keeping, plus the referring site:
    the Referer header's host when it's another site, or one carried from the last page."""
    from app.platform import domain

    out = {k: " ".join(str(params.get(k, "")).split())[:200] for k in SOURCE_KEYS}
    out = {k: v for k, v in out.items() if v}
    host = urlparse(referrer or "").netloc.split(":")[0].lower()[:200]
    if host and host != domain() and not host.endswith(f".{domain()}"):
        out["referrer"] = host
    return out


def suggest_slug(hoa_name: str) -> str:
    """A web address to start from, like birch-grove for Birch Grove HOA."""
    words = re.findall(r"[a-z0-9]+", hoa_name.lower())
    drop = {"hoa", "homeowners", "homeowner", "association", "assn", "inc", "the", "of"}
    slug = "-".join(w for w in words if w not in drop)[:30].strip("-")
    return slug if len(slug) >= 3 and slug[0].isalpha() else ""


def free_slug(db: Session, hoa_name: str) -> str:
    """The suggested web address for this HOA that nobody has yet, or "" if none is."""
    from app.platform import SignupError, clean_slug, slug_taken

    base = suggest_slug(hoa_name)
    if not base:
        return ""
    for n in range(1, 10):
        slug = base if n == 1 else f"{base[:27].rstrip('-')}-{n}"
        try:
            slug = clean_slug(slug)
        except SignupError:
            continue
        if not slug_taken(db, slug):
            return slug
    return ""


def carry(source: dict[str, str]) -> str:
    """A query string that carries what's kept from one page to the next."""
    return f"?{urlencode(source)}" if source else ""


# --- Private links ---------------------------------------------------------------------


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(base_settings().secret_key, salt="access-request")


def link_for(req: AccessRequest | None) -> str:
    """The owner's private link to one request, or (None) to the list of them all."""
    from app.platform import domain

    token = _signer().dumps({"r": req.id if req else 0})
    return f"https://{domain()}/requests/{token}"


def read_link(token: str) -> int:
    """The request id a link names (0 for the list). Raises AccessError."""
    try:
        data = _signer().loads(token, max_age=LINK_DAYS * 86400)
        return int(data["r"])
    except (BadSignature, KeyError, TypeError, ValueError):
        raise AccessError("That link doesn't work any more.") from None


# --- Asking and deciding ---------------------------------------------------------------


def _count(db: Session, *where) -> int:
    since = utcnow() - timedelta(hours=24)
    q = select(func.count()).select_from(AccessRequest).where(AccessRequest.created_at >= since)
    return db.scalar(q.where(*where)) or 0


def ask(
    db: Session,
    *,
    email: str,
    full_name: str,
    hoa_name: str,
    slug: str,
    homes: str,
    managed: str,
    heard: str,
    heard_other: str,
    wants: str,
    source: dict[str, str],
    ip: str,
    agreed: bool = False,
) -> AccessRequest:
    """Check and keep a request, and tell the owner. Raises AccessError."""
    from app.platform import (
        SignupError,
        _clean,
        clean_slug,
        parse_homes,
        slug_taken,
    )
    from app.services import terms
    from app.services.accounts import AccountError, normalise_email

    s = base_settings()
    try:
        email = normalise_email(email)
    except AccountError as exc:
        raise AccessError(str(exc)) from exc
    hoa_name = _clean(hoa_name, 200)
    if len(hoa_name) < 2:
        raise AccessError("Enter your association's name.")
    if not _clean(full_name, 200):
        raise AccessError("Enter your name.")
    try:
        rough = re.search(r"\d[\d,]*", homes or "")  # "about 120" is fine here
        if (homes or "").strip() and not rough:
            raise SignupError("Enter roughly how many homes as a number, or leave it empty.")
        count = parse_homes(rough.group(0) if rough else "")
        slug = clean_slug(slug) if (slug or "").strip() else ""
    except SignupError as exc:
        raise AccessError(str(exc)) from exc
    if slug and slug_taken(db, slug):
        raise AccessError(f"{slug} is taken. Try another name, or leave it empty.")
    if terms.on() and not agreed:
        raise AccessError("Tick the box to agree to the Terms of Service and Privacy Policy.")
    if (
        _count(db) >= max(s.signups_per_day, 1) * 5
        or _count(db, AccessRequest.email == email) >= PER_EMAIL_PER_DAY
        or (ip and _count(db, AccessRequest.ip == ip) >= PER_IP_PER_DAY)
    ):
        raise AccessError("We can't take more requests today. Please try again tomorrow.")
    req = AccessRequest(
        email=email,
        full_name=_clean(full_name, 200),
        hoa_name=hoa_name,
        slug=slug,
        homes=count,
        managed=managed if managed in MANAGED else "",
        heard=heard if heard in HEARD else "",
        heard_other=_clean(heard_other, 200),
        wants=(wants or "").strip()[:2000],
        source=source,
        ip=(ip or "")[:64],
    )
    if terms.on():
        terms.record(req)
    db.add(req)
    db.commit()
    _tell_owner(req)
    return req


def _tell_owner(req: AccessRequest) -> None:
    from app.platform import _send

    to = base_settings().signup_notify_emails.strip()
    if not to:
        log.warning("access request %s: SIGNUP_NOTIFY_EMAILS is empty", req.id)
        return
    try:
        _send(
            to,
            f"Access request: {req.hoa_name}",
            "access_request",
            reply_to=req.email,
            req=req,
            managed=MANAGED.get(req.managed, "not given"),
            heard=HEARD.get(req.heard, "not given"),
            link=link_for(req),
            all_link=link_for(None),
        )
    except EmailSendError:
        log.exception("access request %s: the email to the owner failed", req.id)


def pending(db: Session) -> list[AccessRequest]:
    return list(db.scalars(select(AccessRequest).order_by(AccessRequest.created_at.desc())))


def approve(db: Session, req: AccessRequest, slug: str) -> None:
    """Send them the sign-up link. Raises AccessError (with nothing sent)."""
    from app.platform import SignupError, start_signup

    if req.decision:
        raise AccessError(f"This request was already {req.decision}.")
    try:
        start_signup(
            db,
            email=req.email,
            full_name=req.full_name,
            hoa_name=req.hoa_name,
            slug=slug,
            homes=str(req.homes or ""),
            wants=req.wants,
            ip=req.ip,
            agreed=bool(req.terms_version),
            approved=True,
        )
    except SignupError as exc:
        db.rollback()
        raise AccessError(str(exc)) from exc
    req = db.get(AccessRequest, req.id)
    req.decision = "approved"
    req.decided_at = utcnow()
    db.commit()


def decline(db: Session, req: AccessRequest) -> None:
    if req.decision:
        raise AccessError(f"This request was already {req.decision}.")
    req.decision = "declined"
    req.decided_at = utcnow()
    db.commit()
