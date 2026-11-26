"""Paying for the portal: a monthly plan, and a one-time payment for setup help.

Payment happens on Stripe's own page (Stripe Checkout), so the portal never sees, takes
or keeps a card number. An administrator presses a button on the Billing page; the
portal asks Stripe for a checkout page for this HOA and sends them there. Stripe then
tells the portal what was paid at its webhook, https://WEB_DOMAIN/stripe/webhook, each
call signed with STRIPE_WEBHOOK_SECRET. Only a signed webhook records a payment: coming
back to the portal from Stripe proves nothing.

Changing the card, seeing invoices and cancelling happen on Stripe's own billing page
(its customer portal), which the Manage billing button opens.

Off until STRIPE_SECRET_KEY and a price are set (DEPLOY.md, step 17). A secret key that
starts sk_test_ is Stripe's test mode: no real money moves, and the page says so.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import base_settings
from app.db import utcnow
from app.models import Community, CommunityBilling, User
from app.tenancy import require_community

API = "https://api.stripe.com/v1"
TOLERANCE = 300  # seconds a webhook's signature stays good
PLAN, SETUP = "plan", "setup"
# Subscription states that count as paid up.
PAID = frozenset({"active", "trialing"})
STATUS_WORDS = {
    "active": "Paid",
    "trialing": "In a free trial",
    "past_due": "A payment failed; Stripe is trying again",
    "unpaid": "Unpaid",
    "canceled": "Cancelled",
    "incomplete": "Waiting for the first payment",
    "incomplete_expired": "The first payment didn't go through",
    "paused": "Paused",
}
# Where Stripe's own pages live; the portal sends people nowhere else.
CHECKOUT_HOST = "checkout.stripe.com"
PORTAL_HOST = "billing.stripe.com"


class BillingError(Exception):
    """Stripe couldn't do it; the message is for the administrator."""


def _key() -> str:
    return base_settings().stripe_secret_key.strip()


def offered(kind: str) -> bool:
    s = base_settings()
    price = s.stripe_plan_price_id if kind == PLAN else s.stripe_setup_price_id
    return bool(_key() and price.strip())


def test_mode() -> bool:
    return _key().startswith(("sk_test_", "rk_test_"))


def account(db: Session) -> CommunityBilling | None:
    return db.scalar(select(CommunityBilling))


def _account_row(db: Session) -> CommunityBilling:
    row = account(db)
    if row is None:
        row = CommunityBilling(status="")
        db.add(row)
        db.flush()
    return row


def is_paid(db: Session) -> bool:
    row = account(db)
    return row is not None and row.status in PAID


def status_words(row: CommunityBilling | None) -> str:
    if row is None or not row.status:
        return "Not started"
    return STATUS_WORDS.get(row.status, row.status.replace("_", " ").capitalize())


def _post(path: str, data: dict[str, str]) -> dict:
    """One call to Stripe's API, as this deployment's account."""
    try:
        resp = httpx.post(f"{API}/{path}", data=data, auth=(_key(), ""), timeout=20)
    except httpx.HTTPError:
        raise BillingError("Stripe couldn't be reached. Try again in a minute.") from None
    if resp.status_code >= 400:
        raise BillingError("Stripe couldn't open that page. Try again in a minute.")
    return resp.json()


def _stripe_page(body: dict, host: str) -> str:
    url = str(body.get("url") or "")
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != host:
        raise BillingError("Stripe didn't give a page to go to. Try again in a minute.")
    return url


def checkout(db: Session, user: User, kind: str, base_url: str) -> str:
    """The Stripe Checkout page to send this administrator to, to pay for `kind`."""
    if not offered(kind):
        raise BillingError("Payments aren't open yet.")
    s = base_settings()
    cid = str(require_community())
    row = account(db)
    if kind == PLAN and row is not None and row.status in PAID:
        raise BillingError("Your plan is already paid. Manage billing changes or cancels it.")
    base_url = base_url.rstrip("/")
    data = {
        "mode": "subscription" if kind == PLAN else "payment",
        "line_items[0][price]": (
            s.stripe_plan_price_id if kind == PLAN else s.stripe_setup_price_id
        ),
        "line_items[0][quantity]": "1",
        "success_url": f"{base_url}/billing?paid={kind}",
        "cancel_url": f"{base_url}/billing",
        "client_reference_id": cid,
        "metadata[community_id]": cid,
        "metadata[kind]": kind,
    }
    if row is not None and row.customer_id:
        data["customer"] = row.customer_id
    else:
        data["customer_email"] = user.email
    if kind == PLAN:
        data["subscription_data[metadata][community_id]"] = cid
    else:
        data["customer_creation"] = "always"
        data["payment_intent_data[metadata][community_id]"] = cid
    return _stripe_page(_post("checkout/sessions", data), CHECKOUT_HOST)


def manage(db: Session, base_url: str) -> str:
    """Stripe's own billing page for this HOA: card, invoices, cancelling."""
    row = account(db)
    if row is None or not row.customer_id:
        raise BillingError("There's nothing to manage yet.")
    body = _post(
        "billing_portal/sessions",
        {"customer": row.customer_id, "return_url": base_url.rstrip("/") + "/billing"},
    )
    return _stripe_page(body, PORTAL_HOST)


# --- The webhook ------------------------------------------------------------------------


def verify(payload: bytes, header: str, secret: str, now: float | None = None) -> dict:
    """The event, if Stripe signed it with `secret` in the last five minutes."""
    stamp, signatures = "", []
    for part in (header or "").split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            stamp = value
        elif name == "v1":
            signatures.append(value)
    if not stamp.isdigit() or not signatures or not secret:
        raise BillingError("unsigned")
    if abs((now if now is not None else time.time()) - int(stamp)) > TOLERANCE:
        raise BillingError("too old")
    expected = hmac.new(secret.encode(), stamp.encode() + b"." + payload, hashlib.sha256)
    if not any(hmac.compare_digest(expected.hexdigest(), s) for s in signatures):
        raise BillingError("bad signature")
    try:
        event = json.loads(payload)
    except ValueError:
        raise BillingError("not JSON") from None
    if not isinstance(event, dict):
        raise BillingError("not an event")
    return event


def _community(obj: dict) -> int | None:
    raw = str(
        (obj.get("metadata") or {}).get("community_id") or obj.get("client_reference_id") or ""
    )
    return int(raw) if raw.isdigit() else None


def _period_end(sub: dict) -> datetime | None:
    # Newer Stripe API versions keep the period on each subscription item.
    end = sub.get("current_period_end")
    if end is None:
        items = (sub.get("items") or {}).get("data") or []
        end = items[0].get("current_period_end") if items else None
    return datetime.fromtimestamp(int(end), UTC) if end else None


def handle(event: dict) -> str:
    """Record what the event says was paid. Returns what it did, for the log."""
    from app.db import session_factory
    from app.tenancy import for_community

    kind = str(event.get("type") or "")
    obj = (event.get("data") or {}).get("object") or {}
    if kind not in (
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
    ):
        return "ignored"
    cid = _community(obj)
    if cid is None:
        return "no community"
    with session_factory()() as db:
        if db.get(Community, cid) is None:
            return "no community"
    with for_community(cid), session_factory()() as db:
        row = _account_row(db)
        if obj.get("customer"):
            row.customer_id = str(obj["customer"])[:255]
        if kind.startswith("checkout.session."):
            paid = obj.get("payment_status") in ("paid", "no_payment_required")
            what = (obj.get("metadata") or {}).get("kind")
            if what == PLAN and obj.get("subscription"):
                row.subscription_id = str(obj["subscription"])[:255]
                if paid and row.status not in PAID:
                    row.status = "active"
            elif what == SETUP and paid:
                row.setup_paid_at = utcnow()
                row.setup_paid_cents = int(obj.get("amount_total") or 0)
        else:
            row.subscription_id = str(obj.get("id") or row.subscription_id)[:255]
            status = "canceled" if kind.endswith(".deleted") else str(obj.get("status") or "")
            # Stripe may send the "incomplete" of a new plan after the payment that ended it.
            if not (status == "incomplete" and row.status in PAID):
                row.status = status[:40]
            row.current_period_end = _period_end(obj)
        row.updated_at = utcnow()
        db.commit()
    return "recorded"
