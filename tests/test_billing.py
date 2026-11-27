"""Paying for the portal on Stripe's own page (app/services/billing.py), in Stripe test mode.

Nothing here reaches Stripe: its API is replaced, and webhooks are signed here with a
made-up test secret.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from sqlalchemy import select

from app import communities
from app.config import base_settings
from app.models import CommunityBilling
from app.permissions import Role
from app.services import billing
from tests.conftest import Client

SECRET = "whsec_test_made_up"


@pytest.fixture
def stripe(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_made_up")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("STRIPE_PLAN_PRICE_ID", "price_plan")
    monkeypatch.setenv("STRIPE_SETUP_PRICE_ID", "price_setup")
    monkeypatch.setenv("STRIPE_PLAN_WORDS", "$10 a month")
    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    base_settings.cache_clear()
    communities.clear_cache()
    calls = []

    def post(path, data):
        calls.append((path, data))
        if path == "checkout/sessions":
            return {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}
        return {"url": "https://billing.stripe.com/p/session/test_1"}

    monkeypatch.setattr(billing, "_post", post)
    yield calls
    base_settings.cache_clear()
    communities.clear_cache()


def _signed(event: dict, secret: str = SECRET, at: int | None = None) -> tuple[bytes, str]:
    body = json.dumps(event).encode()
    at = at or int(time.time())
    sig = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    return body, f"t={at},v1={sig}"


def _send(event: dict, **kw):
    from app.main import create_app

    body, header = _signed(event, **kw)
    platform = Client(create_app(), base_url="https://example.org")
    return platform.post(
        "/stripe/webhook",
        content=body,
        headers={"Stripe-Signature": header, "Content-Type": "application/json"},
    )


def _row(db):
    db.expire_all()
    return db.scalar(select(CommunityBilling))


def test_billing_is_hidden_until_stripe_is_set_up(client_for):
    admin = client_for(Role.ADMIN)
    assert admin.get("/billing").status_code == 404
    assert admin.post_form("/billing/plan").status_code == 404


def test_the_plan_is_paid_on_stripes_page_and_recorded_by_the_webhook(client_for, db, stripe):
    admin = client_for(Role.ADMIN)
    page = admin.get("/billing").text
    assert "Test mode" in page and "$10 a month" in page and "Not started" in page
    resp = admin.post_form("/billing/plan")
    assert resp.status_code == 303
    assert resp.headers["location"] == "https://checkout.stripe.com/c/pay/cs_test_1"
    path, data = stripe[-1]
    assert path == "checkout/sessions" and data["mode"] == "subscription"
    assert data["line_items[0][price]"] == "price_plan"
    assert (
        data["metadata[community_id]"] == "1" == data["subscription_data[metadata][community_id]"]
    )
    assert data["customer_email"] == admin.user.email
    assert not any("card" in k for k in data)  # Stripe's page takes the card, never the portal

    # Coming back from Stripe records nothing; only the signed webhook does.
    assert "Stripe is confirming the payment" in admin.get("/billing?paid=plan").text
    assert _row(db) is None
    done = {
        "type": "checkout.session.completed",
        "data": {"object": {
            "mode": "subscription", "customer": "cus_1", "subscription": "sub_1",
            "payment_status": "paid", "client_reference_id": "1",
            "metadata": {"community_id": "1", "kind": "plan"},
        }},
    }  # fmt: skip
    assert _send(done).status_code == 200
    row = _row(db)
    assert (row.customer_id, row.subscription_id, row.status) == ("cus_1", "sub_1", "active")
    assert billing.is_paid(db) and "Start the monthly plan" not in admin.get("/billing").text

    # A late "incomplete" doesn't undo the payment; a renewal date and a cancel do land.
    sub = {"id": "sub_1", "customer": "cus_1", "status": "incomplete",
           "metadata": {"community_id": "1"},
           "items": {"data": [{"current_period_end": 1798761600}]}}  # fmt: skip
    _send({"type": "customer.subscription.created", "data": {"object": sub}})
    assert _row(db).status == "active"
    _send(
        {"type": "customer.subscription.updated", "data": {"object": {**sub, "status": "past_due"}}}
    )
    row = _row(db)
    assert row.status == "past_due" and row.current_period_end.year == 2027
    assert "A payment failed" in admin.get("/billing").text
    _send(
        {"type": "customer.subscription.deleted", "data": {"object": {**sub, "status": "canceled"}}}
    )
    assert _row(db).status == "canceled" and not billing.is_paid(db)

    resp = admin.post_form("/billing/manage/open")
    assert resp.headers["location"] == "https://billing.stripe.com/p/session/test_1"
    assert stripe[-1] == (
        "billing_portal/sessions",
        {"customer": "cus_1", "return_url": "http://testserver/billing"},
    )
    # A new plan goes to the same Stripe customer.
    admin.post_form("/billing/plan")
    assert stripe[-1][1]["customer"] == "cus_1" and "customer_email" not in stripe[-1][1]


def test_setup_help_is_a_one_time_payment(client_for, db, stripe):
    admin = client_for(Role.ADMIN)
    assert '<a href="/billing">Pay for setup help</a>' in admin.get("/setup").text
    admin.post_form("/billing/setup")
    data = stripe[-1][1]
    assert data["mode"] == "payment" and data["line_items[0][price]"] == "price_setup"
    assert data["payment_intent_data[metadata][community_id]"] == "1"
    obj = {"mode": "payment", "customer": "cus_2", "payment_status": "unpaid",
           "amount_total": 25000, "metadata": {"community_id": "1", "kind": "setup"}}  # fmt: skip
    _send({"type": "checkout.session.completed", "data": {"object": obj}})
    assert _row(db).setup_paid_at is None  # a bank payment still on its way
    obj["payment_status"] = "paid"
    _send({"type": "checkout.session.async_payment_succeeded", "data": {"object": obj}})
    row = _row(db)
    assert row.setup_paid_at is not None and row.setup_paid_cents == 25000
    assert "Pay for setup help" not in admin.get("/billing").text


def test_the_webhook_takes_only_what_stripe_signed(db, stripe):
    event = {"type": "checkout.session.completed", "data": {"object": {
        "customer": "cus_x", "subscription": "sub_x", "payment_status": "paid",
        "metadata": {"community_id": "1", "kind": "plan"},
    }}}  # fmt: skip
    assert _send(event, secret="whsec_someone_else").status_code == 400
    assert _send(event, at=int(time.time()) - 3600).status_code == 400  # replayed later
    from app.main import create_app

    platform = Client(create_app(), base_url="https://example.org")
    assert platform.post("/stripe/webhook", content=b"{}").status_code == 400
    assert _row(db) is None
    # An HOA that doesn't exist, and events we don't use, change nothing.
    event["data"]["object"]["metadata"]["community_id"] = "999"
    assert _send(event).status_code == 200 and _row(db) is None
    assert _send({"type": "invoice.created", "data": {"object": {}}}).status_code == 200


def test_only_stripes_own_pages_are_followed(monkeypatch, client_for, db, stripe):
    monkeypatch.setattr(billing, "_post", lambda path, data: {"url": "https://example.com/pay"})
    resp = client_for(Role.ADMIN).post_form("/billing/plan")
    assert resp.headers["location"] == "/billing"
    assert client_for(Role.BOARD).post_form("/billing/plan").status_code == 403
