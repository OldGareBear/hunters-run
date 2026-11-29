"""New HOAs ask for access, and the owner approves each one (app/access.py)."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import communities
from app.config import base_settings
from app.db import session_factory
from app.models import AccessRequest, Community, SignupRequest
from app.services import billing
from app.tenancy import for_community
from tests.test_signup import _at, _post

REQUEST = {
    "full_name": "Pat Doe",
    "email": "Pat@Example.com",
    "hoa_name": "Birch Grove HOA",
    "homes": "about 120",
    "managed": "self",
    "heard": "ad",
    "heard_other": "",
    "slug": "",
    "wants": "Finding old minutes",
}


@pytest.fixture
def asking(monkeypatch):
    """The deployment serves example.org with sign-up by request, as it is by default."""
    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    monkeypatch.setenv("PLATFORM_EMAIL_FROM", "Acme Commons <hello@acme.example>")
    monkeypatch.setenv("SIGNUP_NOTIFY_EMAILS", "owner@acme.example")
    monkeypatch.delenv("SIGNUP_BY_REQUEST", raising=False)
    base_settings.cache_clear()
    communities.clear_cache()
    yield base_settings()
    base_settings.cache_clear()
    communities.clear_cache()


def _owner_link(outbox) -> str:
    mail = outbox[-1]
    assert mail.to == "owner@acme.example"
    return re.search(r"https://example\.org(/requests/[^\s\"<]+)", mail.text).group(1)


def _ask(c, outbox, **change):
    page = c.get("/start?utm_source=google&utm_campaign=boards-ny&gclid=abc123&junk=x")
    source = re.search(r'name="source" value="([^"]*)"', page.text).group(1)
    return _post(c, "/start", {**REQUEST, **change, "source": source.replace("&amp;", "&")})


def test_requests_are_the_default_and_the_home_page_asks_for_them(asking):
    assert asking.signup_by_request is True
    page = _at("https://example.org").get("/?utm_source=google&utm_campaign=boards-ny").text
    assert "Request access" in page and "Start your association" not in page
    # The ad's tags ride along to the form, so the request can say where it came from.
    assert 'href="/start?utm_source=google&amp;utm_campaign=boards-ny"' in page
    form = _at("https://example.org").get("/start").text
    for part in (
        "Who runs your association",
        "How did you hear",
        "Number of homes",
        'name="source"',
    ):
        assert part in form
    assert "Choose your password" not in form


def test_a_request_is_kept_with_where_it_came_from_and_emailed_to_the_owner(asking, db, outbox):
    c = _at("https://example.org")
    resp = _ask(c, outbox)
    assert resp.status_code == 200 and "we have your request" in resp.text
    req = db.scalar(select(AccessRequest))
    assert (req.email, req.homes, req.managed, req.heard) == ("pat@example.com", 120, "self", "ad")
    assert req.source == {"utm_source": "google", "utm_campaign": "boards-ny", "gclid": "abc123"}
    assert req.decision == "" and db.scalar(select(SignupRequest)) is None

    mail = outbox[-1]
    assert mail.to == "owner@acme.example" and "Birch Grove HOA" in mail.subject
    assert mail.reply_to == "pat@example.com"
    for part in ("Pat Doe", "120", "We manage it ourselves", "An ad", "utm_campaign=boards-ny"):
        assert part in mail.text
    assert "Finding old minutes" in mail.text
    assert len(re.findall(r"https://example\.org/requests/", mail.text)) == 2  # it + the list
    # Nothing was sent to Pat yet.
    assert all(m.to != "pat@example.com" for m in outbox)


def test_approving_sends_the_sign_up_link_and_the_free_month_starts_with_the_portal(
    asking, db, outbox
):
    c = _at("https://example.org")
    _ask(c, outbox)
    link = _owner_link(outbox)

    owner = _at("https://example.org")
    page = owner.get(link)
    assert page.status_code == 200 and "Birch Grove HOA" in page.text
    assert 'name="robots" content="noindex"' in page.text
    assert 'value="birch-grove"' in page.text  # a web address to start from

    done = _post(owner, f"{link}/approve", {"slug": "birch"})
    assert done.status_code == 200 and "Approved" in done.text
    mail = outbox[-1]
    assert mail.to == "pat@example.com" and mail.subject == "Start Birch Grove HOA's portal"
    assert mail.reply_to == "owner@acme.example"
    assert "Thanks for asking to try Acme Commons" in mail.text
    confirm = re.search(r"https://example\.org(/start/confirm/\S+)", mail.text).group(1)
    db.expire_all()
    assert db.scalar(select(AccessRequest)).decision == "approved"
    assert db.scalar(select(Community).where(Community.slug == "birch")) is None

    # Pat follows the link as anyone who signed up would, and the portal (and its free
    # month) starts then.
    pat = _at("https://example.org")
    assert "Create Birch Grove HOA" in pat.get(confirm).text
    made = _post(pat, confirm)
    assert made.status_code == 303
    assert made.headers["location"].startswith("https://example.org/birch/invite/")
    birch = db.scalar(select(Community).where(Community.slug == "birch"))
    with for_community(birch.id), session_factory()() as bdb:
        assert billing.account(bdb).trial_ends_at is not None

    # Approving twice sends nothing more.
    sent = len(outbox)
    again = _post(owner, f"{link}/approve", {"slug": "birch"})
    assert again.status_code == 400 and len(outbox) == sent


def test_approving_with_a_taken_address_says_so_and_sends_nothing(asking, db, outbox):
    from app.models import Community as C

    db.add(C(slug="birch", name="Birch HOA", settings={}))
    db.commit()
    _ask(_at("https://example.org"), outbox)
    link = _owner_link(outbox)
    owner = _at("https://example.org")
    sent = len(outbox)
    resp = _post(owner, f"{link}/approve", {"slug": "birch"})
    assert resp.status_code == 400 and "taken" in resp.text
    assert len(outbox) == sent
    db.expire_all()
    assert db.scalar(select(AccessRequest)).decision == ""


def test_declining_sends_nothing(asking, db, outbox):
    _ask(_at("https://example.org"), outbox)
    link = _owner_link(outbox)
    owner = _at("https://example.org")
    sent = len(outbox)
    resp = _post(owner, f"{link}/decline")
    assert resp.status_code == 200 and "Declined" in resp.text
    assert len(outbox) == sent
    db.expire_all()
    assert db.scalar(select(AccessRequest)).decision == "declined"
    assert "Approve" not in owner.get(link).text


def test_the_list_shows_every_request(asking, db, outbox):
    c = _at("https://example.org")
    _ask(c, outbox)
    _ask(c, outbox, hoa_name="Oak Hill Association", email="sam@example.com", heard="someone")
    all_link = re.findall(r"https://example\.org(/requests/[^\s\"<]+)", outbox[-1].text)[1]
    page = _at("https://example.org").get(all_link).text
    assert "Birch Grove HOA" in page and "Oak Hill Association" in page
    assert "boards-ny" in page and "Waiting" in page


def test_a_made_up_or_old_owner_link_opens_nothing(asking, db, outbox, monkeypatch):
    from app import access

    _ask(_at("https://example.org"), outbox)
    link = _owner_link(outbox)
    owner = _at("https://example.org")
    assert owner.get("/requests/nonsense").status_code == 404
    assert owner.get(link + "x").status_code == 404
    assert _post(owner, "/requests/nonsense/approve", {"slug": "birch"}).status_code == 404

    real = access._signer
    monkeypatch.setattr(access, "LINK_DAYS", -1)  # every link is already too old
    assert owner.get(link).status_code == 404
    monkeypatch.setattr(access, "_signer", real)


def test_requests_check_what_they_are_given(asking, db, outbox):
    c = _at("https://example.org")
    for change, error in (
        ({"email": "nope"}, "email"),
        ({"hoa_name": ""}, "association"),
        ({"full_name": ""}, "name"),
        ({"homes": "lots"}, "homes"),
    ):
        resp = _ask(c, outbox, **change)
        assert resp.status_code == 400 and error in resp.text, change
    assert db.scalar(select(AccessRequest)) is None
    # A robot filling the hidden field is thanked and nothing is kept.
    resp = _ask(c, outbox, website="http://spam.example")
    assert "we have your request" in resp.text and db.scalar(select(AccessRequest)) is None


def test_requests_are_limited_each_day(asking, db, outbox, monkeypatch):
    from app import access
    from app.db import utcnow

    monkeypatch.setattr(access, "PER_EMAIL_PER_DAY", 2)
    c = _at("https://example.org")
    assert _ask(c, outbox).status_code == 200
    assert _ask(c, outbox).status_code == 200
    assert _ask(c, outbox).status_code == 400
    old = db.scalars(select(AccessRequest)).all()
    for r in old:
        r.created_at = utcnow() - timedelta(days=2)
    db.commit()
    assert _ask(c, outbox).status_code == 200


def test_open_sign_up_still_works_when_requests_are_off(asking, monkeypatch):
    monkeypatch.setenv("SIGNUP_BY_REQUEST", "false")
    base_settings.cache_clear()
    page = _at("https://example.org").get("/").text
    assert "Start your association" in page and "Request access" not in page
    assert "Web address" in _at("https://example.org").get("/start").text
