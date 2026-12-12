"""The platform's own address: WEB_DOMAIN itself and www under it, where a new HOA signs up.

Signing up asks for the HOA's name, the name its address will use, and who is starting
it. Nothing is created yet: the person gets a link by email, and following it (and
pressing the button there, so a mail scanner opening the link creates nothing) creates
the HOA at https://WEB_DOMAIN/NAME with them as its first administrator. They then set
their password at their new address, on the usual invite page. Whoever is in
SIGNUP_NOTIFY_EMAILS hears about each new HOA.

No Hunter here: the platform's pages never reach the language model, so nobody can use
it without an account. A new HOA starts with a small Hunter budget
(SIGNUP_HUNTER_BUDGET_USD), and at most SIGNUPS_PER_DAY sign-ups start in any 24 hours.

These pages run for no community: they read and write only communities and
signup_requests, which belong to none.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import access
from app.config import Settings, base_settings
from app.db import get_db, session_factory, utcnow
from app.email.providers import EmailSendError, OutgoingEmail, provider_for
from app.models import Community, Invite, SignupRequest, as_utc
from app.permissions import Role
from app.routes import dogstorm
from app.security.auth import CSRFError, client_ip, csrf_protect
from app.security.tokens import hash_token, new_token
from app.tenancy import for_community
from app.web import STATIC_DIR, asset, render, templates

log = logging.getLogger(__name__)

LINK_HOURS = 48
PER_EMAIL_PER_DAY = 3
PER_IP_PER_DAY = 5
SLUG_RE = re.compile(r"[a-z][a-z0-9-]{1,28}[a-z0-9]")
# Names a community can't take: the platform's own (its pages are paths on the domain,
# like a community's address), and ones people would take for it.
RESERVED = frozenset(
    "www start signup sign-up login app api admin mail email smtp imap static assets help "
    "support status docs blog news about pricing billing account accounts portal hoa test "
    "demo staging dev requests terms privacy stripe dropbox wake healthz robots sitemap "
    "favicon icons dogstorm".split()
)

_mail = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parent / "templates" / "emails"),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def domain(s: Settings | None = None) -> str:
    return (s or base_settings()).web_domain.strip().strip(".").lower()


def is_platform_host(host: str) -> bool:
    d = domain()
    host = host.split(":")[0].strip().lower()
    return bool(d) and host in (d, f"www.{d}")


def platform_settings() -> Settings:
    """The deployment's settings, sending from the platform's own address."""
    s = base_settings()
    return s.model_copy(update={**s.platform_mail, "email_reply_to": s.platform_email_reply_to})


def _send(to: str, subject: str, template: str, reply_to: str = "", **ctx) -> None:
    s = platform_settings()
    # The layout names the sender as hoa_name: here, the platform.
    ctx = {"platform_name": s.platform_name, "hoa_name": s.platform_name, **ctx}
    text = _mail.get_template(f"{template}.txt").render(**ctx)
    html = _mail.get_template(f"{template}.html").render(**ctx)
    provider_for(s).send(
        OutgoingEmail(to=to, subject=subject, text=text, html=html, reply_to=reply_to)
    )


# --- What a sign-up checks ------------------------------------------------------------


class SignupError(Exception):
    pass


def _clean(value: str, limit: int) -> str:
    return " ".join((value or "").split())[:limit]


def clean_slug(value: str) -> str:
    slug = (value or "").strip().lower()
    if not SLUG_RE.fullmatch(slug) or "--" in slug:
        raise SignupError(
            "Use 3 to 30 lower-case letters, digits and hyphens for the web address, "
            "starting with a letter."
        )
    if slug in RESERVED:
        raise SignupError(f"{slug} is taken. Try another name.")
    return slug


def parse_homes(homes: str) -> int | None:
    """The number of homes someone typed, or None. Raises SignupError."""
    if not (homes or "").strip():
        return None
    try:
        count = int(homes.strip().replace(",", ""))
    except ValueError:
        raise SignupError(
            "Enter the number of homes or units as a number, or leave it empty."
        ) from None
    if not 1 <= count <= 100_000:
        raise SignupError("Enter the number of homes or units as a number, or leave it empty.")
    return count


def address_for(slug: str) -> str:
    """A new HOA's web address: a path on the domain, named by its slug."""
    return f"https://{domain()}/{slug}"


def shown_address(slug: str) -> str:
    return f"{domain()}/{slug}"


def slug_taken(db: Session, slug: str) -> bool:
    from app.communities import community_at, community_for_host

    if db.scalar(select(Community.id).where(Community.slug == slug)):
        return True
    # Someone may already answer there: at the path, or (set by hand) as a name.
    if community_at(domain(), f"/{slug}") is not None:
        return True
    return community_for_host(f"{slug}.{domain()}") is not None


def _count(db: Session, *where) -> int:
    since = utcnow() - timedelta(hours=24)
    q = select(func.count()).select_from(SignupRequest).where(SignupRequest.created_at >= since)
    return db.scalar(q.where(*where)) or 0


def start_signup(
    db: Session,
    *,
    email: str,
    full_name: str,
    hoa_name: str,
    slug: str,
    homes: str,
    wants: str,
    ip: str,
    agreed: bool = False,
    approved: bool = False,
) -> None:
    """Check the request, record it and email its link. Raises SignupError. approved: the
    owner let this one in (app/access.py), so the day's limits don't apply."""
    from app.services import terms
    from app.services.accounts import AccountError, normalise_email

    s = base_settings()
    try:
        email = normalise_email(email)
    except AccountError as exc:
        raise SignupError(str(exc)) from exc
    hoa_name = _clean(hoa_name, 200)
    if len(hoa_name) < 2:
        raise SignupError("Enter your association's name.")
    slug = clean_slug(slug)
    if slug_taken(db, slug):
        raise SignupError(f"{shown_address(slug)} is taken. Try another name.")
    count = parse_homes(homes)
    if terms.on() and not agreed and not approved:
        # Someone the owner let in agrees when they create their account instead.
        raise SignupError("Tick the box to agree to the Terms of Service and Privacy Policy.")
    if not approved and (
        _count(db) >= s.signups_per_day
        or _count(db, SignupRequest.email == email) >= PER_EMAIL_PER_DAY
        or (ip and _count(db, SignupRequest.ip == ip) >= PER_IP_PER_DAY)
    ):
        raise SignupError("We can't take more sign-ups today. Please try again tomorrow.")
    token = new_token()
    req = SignupRequest(
        email=email,
        full_name=_clean(full_name, 200),
        hoa_name=hoa_name,
        slug=slug,
        homes=count,
        wants=(wants or "").strip()[:2000],
        ip=ip[:64],
        token_hash=hash_token(token),
        expires_at=utcnow() + timedelta(hours=LINK_HOURS),
    )
    if terms.on() and agreed:
        terms.record(req)
    db.add(req)
    db.flush()
    try:
        _send(
            email,
            f"Start {hoa_name}'s portal" if approved else f"Confirm your email to start {hoa_name}",
            "signup_confirm",
            # Someone the owner let in can write back to the owner.
            reply_to=s.signup_notify_emails.strip() if approved else "",
            approved=approved,
            name=_clean(full_name, 200),
            new_hoa=hoa_name,
            address=address_for(slug),
            link=f"https://{domain()}/start/confirm/{token}",
            hours=LINK_HOURS,
        )
    except EmailSendError:
        db.rollback()
        log.exception("sign-up email failed")
        raise SignupError("We couldn't send your email just now. Please try again later.") from None
    db.commit()


def find_signup(db: Session, token: str) -> SignupRequest | None:
    req = db.scalar(select(SignupRequest).where(SignupRequest.token_hash == hash_token(token)))
    if req is None or req.confirmed_at is not None or as_utc(req.expires_at) <= utcnow():
        return None
    return req


def confirm_signup(db: Session, req: SignupRequest) -> str:
    """Create the HOA and its first administrator's invite. Returns the invite's link."""
    from app.communities import check, clear_cache
    from app.services import trial

    s = base_settings()
    if slug_taken(db, req.slug):
        raise SignupError(f"{shown_address(req.slug)} was taken in the meantime. Sign up again.")
    overrides = {
        "base_url": address_for(req.slug),
        "chat_monthly_budget_usd": s.signup_hunter_budget_usd,
    }
    community = Community(slug=req.slug, name=req.hoa_name, settings={})
    db.add(community)
    db.flush()
    try:
        check(db, community, overrides)
    except ValueError as exc:
        db.rollback()
        raise SignupError(str(exc)) from exc
    community.settings = overrides
    req.confirmed_at = utcnow()
    req.community_id = community.id
    db.commit()
    clear_cache()

    token = new_token()
    with for_community(community.id), session_factory()() as cdb:
        cdb.add(
            Invite(
                email=req.email,
                full_name=req.full_name,
                role=Role.ADMIN.value,
                token_hash=hash_token(token),
                expires_at=utcnow() + timedelta(hours=LINK_HOURS),
            )
        )
        trial.start(cdb)
        cdb.commit()
    log.info("signup: started community %s (%s)", community.id, req.slug)
    _tell_us(req)
    return f"{address_for(req.slug)}/invite/{token}"


def _tell_us(req: SignupRequest) -> None:
    to = base_settings().signup_notify_emails.strip()
    if not to:
        return
    try:
        _send(
            to,
            f"New HOA: {req.hoa_name}",
            "signup_notice",
            req=req,
            address=address_for(req.slug),
        )
    except EmailSendError:
        log.exception("sign-up notice failed")  # the HOA exists either way


# --- Pages ----------------------------------------------------------------------------


# The landing page shows app/static/platform/hero-photo.<ext> in place of its drawing when
# that file exists. hero-photo.txt, if present, gives the photo's description on its first
# line (read out by screen readers) and an optional credit on its second.
HERO_PHOTO_EXTS = (".jpg", ".jpeg", ".png", ".webp")


@lru_cache(maxsize=1)
def hero_photo() -> dict[str, str] | None:
    folder = STATIC_DIR / "platform"
    for ext in HERO_PHOTO_EXTS:
        if (folder / f"hero-photo{ext}").is_file():
            notes = folder / "hero-photo.txt"
            lines = notes.read_text().strip().splitlines() if notes.is_file() else []
            return {
                "url": asset(f"platform/hero-photo{ext}"),
                "alt": lines[0].strip() if lines else "",
                "credit": lines[1].strip() if len(lines) > 1 else "",
            }
    return None


@lru_cache(maxsize=1)
def platform_icon_data() -> str:
    """The platform's tab icon, a simpler cut of its logo, written into the page (see icon_data)."""
    import base64

    data = base64.b64encode((STATIC_DIR / "platform" / "icon.svg").read_bytes()).decode()
    return f"data:image/svg+xml;base64,{data}"


def free_days() -> int:
    """How long a new HOA's free month is, in days (0: no free month)."""
    return max(0, base_settings().trial_days)


templates.env.globals.update(
    hero_photo=hero_photo, platform_icon_data=platform_icon_data, free_days=free_days
)


def _platform_ctx() -> dict[str, str]:
    s = base_settings()
    return {"platform_name": s.platform_name, "domain": domain(s)}


def _page(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    return render(request, f"platform/{name}", status_code, **{**_platform_ctx(), **ctx})


def create_platform_app() -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    static_dir = Path(__file__).resolve().parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    protected = [Depends(csrf_protect)]
    app.include_router(dogstorm.router)  # the Easter egg: no cookies, no database

    def _source(request: Request) -> dict[str, str]:
        return access.source_from(request.query_params, request.headers.get("referer", ""))

    @app.get("/")
    def home(request: Request):
        source = _source(request)
        return _page(
            request,
            "home.html",
            open=base_settings().signup_open,
            by_request=access.by_request(),
            carry=access.carry(source),
            cta="Request access" if access.by_request() else "Start your association's portal",
        )

    @app.get("/start")
    def start_form(request: Request):
        if not base_settings().signup_open:
            return _page(request, "closed.html")
        if access.by_request():
            return _request_form(request, form={}, source=_source(request))
        return _page(request, "start.html", form={})

    def _request_form(request, form, source, status_code=200, errors=(), agreed=False):
        return _page(
            request,
            "request.html",
            status_code,
            form=form,
            source=source,
            agreed=agreed,
            errors=list(errors),
            managed_options=access.MANAGED,
            heard_options=access.HEARD,
        )

    def _ask(request: Request, db: Session, form: dict, agree: str):
        source = access.source_from(form.pop("source"))
        try:
            access.ask(db, **form, source=source, ip=client_ip(request), agreed=bool(agree))
        except access.AccessError as exc:
            return _request_form(request, form, source, 400, [str(exc)], bool(agree))
        return _page(request, "request_sent.html", email=form["email"].strip())

    @app.post("/start", dependencies=protected)
    def start(
        request: Request,
        email: str = Form(""),
        full_name: str = Form(""),
        hoa_name: str = Form(""),
        slug: str = Form(""),
        homes: str = Form(""),
        wants: str = Form(""),
        managed: str = Form(""),
        heard: str = Form(""),
        heard_other: str = Form(""),
        source: str = Form(""),  # hidden; where they came from, as a query string
        agree: str = Form(""),
        website: str = Form(""),  # hidden; people leave it empty
        db: Session = Depends(get_db),
    ):
        if not base_settings().signup_open:
            return _page(request, "closed.html")
        if access.by_request():
            if website.strip():
                return _page(request, "request_sent.html", email=email)
            form = {
                "email": email,
                "full_name": full_name,
                "hoa_name": hoa_name,
                "slug": slug,
                "homes": homes,
                "managed": managed,
                "heard": heard,
                "heard_other": heard_other,
                "wants": wants,
            }
            return _ask(request, db, {**form, "source": dict(parse_qsl(source[:2000]))}, agree)
        form = {
            "email": email,
            "full_name": full_name,
            "hoa_name": hoa_name,
            "slug": slug,
            "homes": homes,
            "wants": wants,
        }
        if website.strip():
            return _page(request, "check_email.html", email=email)
        try:
            start_signup(db, **form, ip=client_ip(request), agreed=bool(agree))
        except SignupError as exc:
            return _page(
                request, "start.html", 400, form=form, agreed=bool(agree), errors=[str(exc)]
            )
        return _page(request, "check_email.html", email=email.strip())

    @app.get("/terms")
    def terms_page(request: Request):
        from app.routes.legal import legal_page

        return legal_page(request, "terms", "platform/base.html", **_platform_ctx())

    @app.get("/privacy")
    def privacy_page(request: Request):
        from app.routes.legal import legal_page

        return legal_page(request, "privacy", "platform/base.html", **_platform_ctx())

    @app.get("/start/confirm/{token}")
    def confirm_form(request: Request, token: str, db: Session = Depends(get_db)):
        req = find_signup(db, token)
        if req is None:
            return _page(request, "invalid_link.html", 404)
        return _page(request, "confirm.html", req=req, token=token, address=address_for(req.slug))

    @app.post("/start/confirm/{token}", dependencies=protected)
    def confirm(request: Request, token: str, db: Session = Depends(get_db)):
        req = find_signup(db, token)
        if req is None:
            return _page(request, "invalid_link.html", 404)
        try:
            link = confirm_signup(db, req)
        except SignupError as exc:
            return _page(request, "start.html", 409, form={}, errors=[str(exc)])
        return RedirectResponse(link, status_code=303)

    # --- The owner's private links (access requests) ----------------------------------

    def _named(db: Session, token: str):
        """The request a private link names, 0 for the list, or None when it doesn't work."""
        from app.models import AccessRequest

        try:
            rid = access.read_link(token)
        except access.AccessError:
            return None
        if rid == 0:
            return 0
        return db.get(AccessRequest, rid)

    def _one(request, db, token, req, status_code=200, errors=(), done=""):
        return _page(
            request,
            "request_one.html",
            status_code,
            req=req,
            token=token,
            errors=list(errors),
            done=done,
            slug=req.slug or access.free_slug(db, req.hoa_name),
            managed=access.MANAGED.get(req.managed, "Not given"),
            heard=access.HEARD.get(req.heard, "Not given"),
            all_link=access.link_for(None),
        )

    @app.get("/requests/{token}")
    def request_view(request: Request, token: str, db: Session = Depends(get_db)):
        req = _named(db, token)
        if req is None:
            return _page(request, "invalid_link.html", 404, owner_link=True)
        if req == 0:
            rows = [(r, access.link_for(r)) for r in access.pending(db)]
            return _page(
                request,
                "requests.html",
                rows=rows,
                managed=access.MANAGED,
                heard=access.HEARD,
            )
        return _one(request, db, token, req)

    @app.post("/requests/{token}/approve", dependencies=protected)
    def request_approve(
        request: Request, token: str, slug: str = Form(""), db: Session = Depends(get_db)
    ):
        req = _named(db, token)
        if not req:
            return _page(request, "invalid_link.html", 404, owner_link=True)
        try:
            access.approve(db, req, slug)
        except access.AccessError as exc:
            req = db.get(type(req), req.id)
            return _one(request, db, token, req, 400, [str(exc)])
        return _one(request, db, token, db.get(type(req), req.id), done="approved")

    @app.post("/requests/{token}/decline", dependencies=protected)
    def request_decline(request: Request, token: str, db: Session = Depends(get_db)):
        req = _named(db, token)
        if not req:
            return _page(request, "invalid_link.html", 404, owner_link=True)
        try:
            access.decline(db, req)
        except access.AccessError as exc:
            return _one(request, db, token, req, 400, [str(exc)])
        return _one(request, db, token, req, done="declined")

    @app.post("/stripe/webhook")
    async def stripe_webhook(request: Request):
        """Stripe says what an HOA paid; only a call it signed is believed."""
        from fastapi.responses import JSONResponse

        from app.services import billing

        secret = base_settings().stripe_webhook_secret
        if not secret:
            return JSONResponse({"error": "not set up"}, status_code=404)
        payload = await request.body()
        try:
            event = billing.verify(payload, request.headers.get("stripe-signature", ""), secret)
        except billing.BillingError:
            return JSONResponse({"error": "bad signature"}, status_code=400)
        log.info("stripe webhook %s: %s", event.get("type"), billing.handle(event))
        return JSONResponse({"received": True})

    @app.get("/dropbox/callback")
    def dropbox_back(request: Request, code: str = "", state: str = "", error: str = ""):
        """Dropbox sends every HOA's administrator here; pass them on to their HOA."""
        from app.services import dropbox_connect as connect

        try:
            target = connect.forward_to(state)
        except (connect.ConnectError, KeyError, ValueError, TypeError):
            return _page(request, "invalid_link.html", 400)
        given = {"code": code, "state": state, "error": error}
        return RedirectResponse(
            f"{target}?{urlencode({k: v for k, v in given.items() if v})}", status_code=303
        )

    @app.middleware("http")
    async def finish(request: Request, call_next):
        from app.main import finish_response

        return finish_response(request, await call_next(request))

    @app.exception_handler(CSRFError)
    async def _csrf(request: Request, exc: CSRFError):
        return _page(
            request,
            "error.html",
            403,
            title="Please try again",
            message="Your form expired. Go back, refresh the page and try again.",
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        return _page(
            request,
            "error.html",
            exc.status_code,
            title="Not found" if exc.status_code == 404 else "Error",
            message="That page doesn't exist." if exc.status_code == 404 else "Please try again.",
        )

    return app
