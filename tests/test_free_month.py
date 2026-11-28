"""A new HOA's free first month (app/services/trial.py): no card, nothing locked."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.config import base_settings
from app.db import utcnow
from app.email.outbox import deliver_pending
from app.permissions import Role
from app.services import billing, trial
from app.tenancy import for_community


@pytest.fixture
def notify(monkeypatch):
    monkeypatch.setenv("SIGNUP_NOTIFY_EMAILS", "owner@acme.example")
    base_settings.cache_clear()
    yield
    base_settings.cache_clear()


def _start(db, days_ago: int = 0):
    ends = trial.start(db, now=utcnow() - timedelta(days=days_ago))
    db.commit()
    return ends


def test_a_new_hoa_gets_thirty_free_days_and_older_ones_none(db):
    assert trial.state(db) is None  # the first community didn't sign up
    ends = _start(db)
    t = trial.state(db)
    assert t.days_left == 30 and t.ends_at == ends and not t.ended and not t.ending_soon


def test_no_free_month_when_turned_off(db, monkeypatch):
    monkeypatch.setenv("TRIAL_DAYS", "0")
    base_settings.cache_clear()
    try:
        assert trial.start(db) is None and trial.state(db) is None
    finally:
        base_settings.cache_clear()


def test_admins_see_the_notice_only_in_the_last_week(client_for, db, notify):
    admin = client_for(Role.ADMIN)
    board = client_for(Role.BOARD)
    _start(db)
    page = admin.get("/setup").text
    assert "Free until" in page and 'class="free-month"' not in page

    _start(db, days_ago=25)
    page = admin.get("/setup").text
    assert "Your free month ends" in page and "We'd like to keep it" in page
    assert 'class="free-month"' not in board.get("/documents").text

    _start(db, days_ago=31)
    page = admin.get("/documents").text
    assert "has ended, and your portal keeps working" in page
    assert admin.get("/documents").status_code == 200  # nothing is locked


def test_keep_tells_us_once_and_the_notice_goes(client_for, db, notify, outbox):
    admin = client_for(Role.ADMIN)
    _start(db, days_ago=25)
    resp = admin.post_form("/free-month/keep", {"next": "/setup"})
    assert resp.status_code == 303 and resp.headers["location"] == "/setup"
    msg = outbox[-1]
    assert msg.to == "owner@acme.example" and msg.reply_to == admin.user.email
    assert "would like to keep" in msg.subject
    sent = len(outbox)
    admin.post_form("/free-month/keep", {"next": "/setup"})
    assert len(outbox) == sent
    page = admin.get("/setup").text
    assert "We'd like to keep it" not in page and "You told us" in page


def test_keep_goes_to_stripe_once_payments_are_open(client_for, db, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_made_up")
    monkeypatch.setenv("STRIPE_PLAN_PRICE_ID", "price_plan")
    base_settings.cache_clear()
    monkeypatch.setattr(
        billing, "_post", lambda path, data: {"url": "https://checkout.stripe.com/c/pay/cs_1"}
    )
    try:
        admin = client_for(Role.ADMIN)
        _start(db, days_ago=25)
        resp = admin.post_form("/free-month/keep", {"next": "/setup"})
        assert resp.headers["location"].startswith("https://checkout.stripe.com/")
    finally:
        base_settings.cache_clear()


def test_without_anyone_to_tell_there_is_no_keep_button(client_for, db):
    admin = client_for(Role.ADMIN)
    _start(db, days_ago=25)
    page = admin.get("/setup").text
    assert "Your free month ends" in page and "We'd like to keep it" not in page


def test_the_worker_reminds_admins_a_week_out_then_tells_us_at_the_end(
    db, make_user, notify, outbox
):
    pat = make_user(Role.ADMIN, "pat@example.com", "Pat Doe")
    make_user(Role.BOARD, "lee@example.com")
    make_user(Role.ADMIN, "gone@example.com", active=False)
    _start(db, days_ago=20)
    assert trial.remind_due(db) == ""

    _start(db, days_ago=24)
    assert trial.remind_due(db) == "reminded"
    deliver_pending(db)
    reminders = [m for m in outbox if "free month ends" in m.subject]
    assert [m.to for m in reminders] == [pat.email]
    assert reminders[0].text.startswith("Hi Pat,") and "Nothing stops working" in reminders[0].text
    assert reminders[0].reply_to == "owner@acme.example"
    assert trial.remind_due(db) == ""  # once

    _start(db, days_ago=31)
    assert trial.remind_due(db) == "ended"
    deliver_pending(db)
    ended = outbox[-1]
    assert ended.to == "owner@acme.example" and "free month ended" in ended.subject
    assert "No one has said" in ended.text
    assert trial.remind_due(db) == ""


def test_a_paid_hoa_hears_nothing(db, make_user, notify, outbox):
    make_user(Role.ADMIN)
    _start(db, days_ago=31)
    billing.account(db).status = "active"
    db.commit()
    assert trial.remind_due(db) == "" and trial.state(db).paid


def test_signing_up_starts_the_free_month(db, monkeypatch):
    from app.models import SignupRequest
    from app.platform import confirm_signup

    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    base_settings.cache_clear()
    try:
        req = SignupRequest(
            email="pat@example.com",
            full_name="Pat Doe",
            hoa_name="Birch Grove HOA",
            slug="birch",
            wants="",
            ip="",
            token_hash="y" * 64,
            expires_at=utcnow() + timedelta(hours=1),
        )
        db.add(req)
        db.commit()
        confirm_signup(db, req)
        from app.db import session_factory

        with for_community(req.community_id), session_factory()() as cdb:
            assert trial.state(cdb).days_left == 30
    finally:
        base_settings.cache_clear()
