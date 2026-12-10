"""Shared helpers for HTML routes: templates, flash messages, redirects, outbox kick."""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from fastapi import BackgroundTasks, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeSerializer
from markupsafe import Markup, escape

from app import answer_format, appearance, brand_icons
from app.config import get_settings
from app.db import session_factory
from app.permissions import ALL_ROLES, SHAREABLE_ROLES, Perm, Role, has_perm
from app.security.auth import CSRF_FIELD, csrf_token_for
from app.urls import PREFIX_KEY, path_for, public_url  # noqa: F401  (re-exported)

log = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
FLASH_COOKIE = "hoa_flash"
# PREFIX_KEY is set when a community is served at a path on the platform's domain
# (app/main.py), like "/birch". Pages, redirects and cookies get it put back on there;
# anything else that names one of its pages, like an address sent back as data, uses
# path_for, or public_url for the full address (both in app/urls.py).


def _serializer() -> URLSafeSerializer:
    return URLSafeSerializer(get_settings().secret_key, salt="flash")


def csrf_input(request: Request) -> Markup:
    return Markup('<input type="hidden" name="{}" value="{}">').format(
        CSRF_FIELD, csrf_token_for(request)
    )


def category_label(key: str, full: bool = False) -> str:
    """A taxonomy category's name; with full, its group's too ("Finance: Budgets")."""
    from app.taxonomy import BY_KEY

    c = BY_KEY.get(key)
    if c is None:
        return key
    group = BY_KEY.get(c.group)
    return f"{group.label}: {c.label}" if full and group and c.is_leaf else c.label


def role_label(role: str) -> str:
    try:
        return Role(role).label
    except ValueError:
        return role


def nl2p(text: str) -> Markup:
    paras = [p.strip() for p in (text or "").split("\n\n") if p.strip()]
    para = Markup("<p>{}</p>")
    br = Markup("<br>")
    return Markup("").join(para.format(escape(p).replace("\n", br)) for p in paras)


# The sign-in page shows app/static/landing.<ext> above the form when that file
# exists. Swap the photo by replacing the file; landing-credit.txt, if present,
# holds a one-line credit shown under it.
LANDING_PHOTO_EXTS = (".jpg", ".jpeg", ".png", ".webp")


@lru_cache(maxsize=1)
def landing_photo() -> dict[str, str] | None:
    for ext in LANDING_PHOTO_EXTS:
        if (STATIC_DIR / f"landing{ext}").is_file():
            credit_file = STATIC_DIR / "landing-credit.txt"
            credit = credit_file.read_text().strip() if credit_file.is_file() else ""
            first_line = credit.splitlines()[0] if credit else ""
            return {"url": f"/static/landing{ext}", "credit": first_line}
    return None


@lru_cache(maxsize=16)
def asset(name: str) -> str:
    """A static file's address with a fingerprint of its contents, so a browser fetches
    the new copy after a deploy instead of keeping an old script or stylesheet."""
    import hashlib

    path = STATIC_DIR / name
    tag = hashlib.sha256(path.read_bytes()).hexdigest()[:10] if path.is_file() else "0"
    return f"/static/{name}?v={tag}"


@lru_cache(maxsize=1)
def icon_data() -> str:
    """The tab icon, written into the page itself, so a browser doesn't ask the server for
    /favicon.ico on every first visit (each such request can start another copy of the
    app)."""
    import base64

    data = base64.b64encode((STATIC_DIR / "icon-32.png").read_bytes()).decode()
    return f"data:image/png;base64,{data}"


def topbar_icon() -> Markup:
    """The HOA's icon for the top bar (its TOPBAR_ICON setting), or nothing. The drawing is
    our own markup, never anything an HOA typed, so it's safe to put in the page as is."""
    return Markup(brand_icons.svg(get_settings().topbar_icon))  # noqa: S704 (our own drawing)


def page_theme(user) -> str | None:
    """The signed-in person's own light or dark choice, for <html data-theme>; None
    follows the device (and is what signed-out pages get)."""
    return appearance.theme(getattr(user, "appearance", None))


def appearance_choices() -> dict[str, str]:
    return appearance.CHOICES


templates.env.globals.update(
    asset=asset,
    icon_data=icon_data,
    topbar_icon=topbar_icon,
    page_theme=page_theme,
    appearance_choices=appearance_choices,
    csrf_input=csrf_input,
    landing_photo=landing_photo,
    has_perm=has_perm,
    Perm=Perm,
    Role=Role,
    ALL_ROLES=ALL_ROLES,
    SHAREABLE_ROLES=SHAREABLE_ROLES,
    role_label=role_label,
    category_label=category_label,
    settings=get_settings,
    board_address=lambda: _board_address(),
)
templates.env.filters["nl2p"] = nl2p


def _board_address() -> str:
    from app.services.inbound_email import board_address

    return board_address()


templates.env.filters["answer"] = answer_format.render


def _reservation_helpers() -> None:
    from app.services import reservations
    from app.services.accounts import may_set_name, may_set_unit

    templates.env.globals.update(
        fmt_when=reservations.fmt_when,
        fmt_time=reservations.fmt_time,
        fmt_minutes=reservations.fmt_minutes,
        space_name=reservations.space_name,
        local_time=reservations.local,
        may_set_name=may_set_name,
        may_set_unit=may_set_unit,
    )


_reservation_helpers()


def _terms_helpers() -> None:
    from app.services import terms

    templates.env.globals.update(terms_on=terms.on, terms_version=terms.version)


_terms_helpers()


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    flash = None
    raw = request.cookies.get(FLASH_COOKIE)
    if raw:
        try:
            flash = _serializer().loads(raw)
        except BadSignature:
            flash = None
        request.state.clear_flash = True
    ctx.setdefault("user", getattr(request.state, "user", None))
    return templates.TemplateResponse(
        request, name, {"flash": flash, **ctx}, status_code=status_code
    )


def safe_next(url: str | None, default: str = "/") -> str:
    """Only allow same-site relative redirects."""
    if not url:
        return default
    parsed = urlparse(url)
    if parsed.scheme or parsed.netloc or not url.startswith("/") or url.startswith("//"):
        return default
    return url


def redirect(url: str, flash: str | None = None, kind: str = "ok") -> RedirectResponse:
    resp = RedirectResponse(url, status_code=303)
    if flash:
        resp.set_cookie(
            FLASH_COOKIE,
            _serializer().dumps({"text": flash, "kind": kind}),
            max_age=60,
            httponly=True,
            secure=get_settings().session_cookie_secure,
            samesite="lax",
        )
    return resp


def _deliver() -> None:
    from app.email.outbox import deliver_pending

    db = session_factory()()
    try:
        deliver_pending(db)
    except Exception:  # pragma: no cover - logged, the worker will retry
        log.exception("inline email delivery failed")
    finally:
        db.close()


def kick_outbox(background: BackgroundTasks) -> None:
    if get_settings().email_send_inline:
        from app.background import run_later

        run_later(background, "outbox", _deliver)
