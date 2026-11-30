"""A new HOA signs up at the platform's own address (app/platform.py)."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import communities
from app.config import base_settings
from app.db import session_factory, utcnow
from app.models import Community, Invite, SignupRequest, User
from app.tenancy import for_community
from tests.conftest import PASSWORD, Client

FORM = {
    "hoa_name": "Birch Grove HOA",
    "slug": "birch",
    "homes": "120",
    "full_name": "Pat Doe",
    "email": "Pat@Example.com",
    "wants": "Finding old minutes",
}


@pytest.fixture
def platform(monkeypatch):
    """The deployment serves example.org, and sign-up sends from the platform's address."""
    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    monkeypatch.setenv("PLATFORM_EMAIL_FROM", "Acme Commons <hello@acme.example>")
    monkeypatch.setenv("SIGNUP_NOTIFY_EMAILS", "owner@acme.example")
    monkeypatch.setenv("SIGNUP_BY_REQUEST", "false")  # tests/test_access.py covers requests
    base_settings.cache_clear()
    communities.clear_cache()
    yield base_settings()
    base_settings.cache_clear()
    communities.clear_cache()


def _at(url: str) -> Client:
    from app.main import create_app

    return Client(create_app(), base_url=url)


def _post(c: Client, url: str, data: dict | None = None):
    if not c.cookies.get("hoa_csrf"):
        c.get("/start")
    return c.post(
        url, data={**(data or {}), "csrf_token": c.cookies.get("hoa_csrf")}, follow_redirects=False
    )


def _link(outbox) -> str:
    return re.search(r"https://example\.org/start/confirm/\S+", outbox[-1].text).group(0)


def test_the_platform_address_offers_sign_up(platform):
    for url in ("https://example.org", "https://www.example.org"):
        page = _at(url).get("/")
        assert page.status_code == 200
        assert "Acme Commons" in page.text and 'href="/start"' in page.text
        for part in (
            "A record your board can follow",
            "Hunter",
            "When it's time to hand off",
            "Want us to do the setup?",
            "How it works",
            "HOA and condo boards",  # condo associations are just as welcome
        ):
            assert part in page.text
        assert "homeowner" not in page.text.lower()
    assert "Your association's name" in _at("https://example.org").get("/start").text
    # Other names under the domain are still no one's.
    assert _at("https://typo.example.org").get("/").status_code == 404


def test_how_it_works_says_what_each_step_gets_the_board(platform):
    page = _at("https://example.org").get("/").text
    head, rest = page.split("</header>", 1)
    # The top bar points to the steps and asks nothing of anyone yet.
    assert 'href="#how"' in head and 'href="/start' not in head
    how = rest.split('id="how"', 1)[1].split("</section>", 1)[0]
    for part in (
        "Bring in your documents",
        "Answers to anything your documents cover",
        "To-dos from your minutes",
        "Copy the board's portal address on email",
        "never sends from it",
        "next moves",
        "never to management",
        "Invite your board, manager and owners",
    ):
        assert part in how, part


def test_the_landing_page_shows_the_logo_and_the_drawing_or_a_photo(
    platform, tmp_path, monkeypatch
):
    from app import platform as platform_mod

    page = _at("https://example.org").get("/").text
    assert "/static/platform/mark.svg?v=" in page and "/static/platform/hero.svg?v=" in page
    assert "/static/platform.css?v=" in page
    for path in (
        "/static/platform/mark.svg",
        "/static/platform/icon.svg",
        "/static/platform/hero.svg",
        "/static/platform.css",
    ):
        assert _at("https://example.org").get(path).status_code == 200

    (tmp_path / "platform").mkdir()
    (tmp_path / "platform" / "hero-photo.webp").write_bytes(b"RIFF")
    (tmp_path / "platform" / "hero-photo.txt").write_text("Houses by a pond\nPhoto: Pat Doe\n")
    monkeypatch.setattr(platform_mod, "STATIC_DIR", tmp_path)
    platform_mod.hero_photo.cache_clear()
    try:
        photo = platform_mod.hero_photo()
        assert photo["alt"] == "Houses by a pond" and photo["credit"] == "Photo: Pat Doe"
        assert photo["url"].startswith("/static/platform/hero-photo.webp")
    finally:
        platform_mod.hero_photo.cache_clear()


def test_the_landing_page_wakes_the_database_from_its_script(platform, monkeypatch):
    from app import main as app_main
    from app import wake

    c = _at("https://example.org")
    monkeypatch.setattr(app_main, "community_for", lambda scope: pytest.fail("looked up"))
    page = c.get("/").text
    assert '<script src="/static/wake.js?v=' in page and "data:image/svg+xml;base64," in page
    from app.platform import platform_icon_data

    assert platform_icon_data() in page  # the tab gets the simpler cut of the logo
    assert "/wake" in c.get("/static/wake.js").text
    wake.reset()
    assert c.post("/wake").status_code == 204
    assert c.get("/favicon.ico").headers["content-type"] == "image/png"
    wake.reset()
    assert "wake.js" not in c.get("/start").text  # sign-up's own pages read the database


def test_sign_up_is_closed_without_the_platforms_address(monkeypatch):
    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    base_settings.cache_clear()
    try:
        c = _at("https://example.org")
        assert "not taking new associations" in c.get("/").text
        assert "not taking new associations" in c.get("/start").text
    finally:
        base_settings.cache_clear()


def test_signing_up_creates_the_hoa_only_once_the_email_is_confirmed(platform, db, outbox):
    c = _at("https://example.org")
    resp = _post(c, "/start", FORM)
    assert resp.status_code == 200 and "Check your email" in resp.text
    assert outbox[-1].to == "pat@example.com"
    assert "https://example.org/birch" in outbox[-1].text
    assert db.scalar(select(Community).where(Community.slug == "birch")) is None

    link = _link(outbox).removeprefix("https://example.org")
    page = c.get(link)  # opening the link (or a mail scanner opening it) creates nothing
    assert "Create Birch Grove HOA" in page.text
    assert db.scalar(select(Community).where(Community.slug == "birch")) is None

    done = _post(c, link)
    assert done.status_code == 303
    invite_url = done.headers["location"]
    assert invite_url.startswith("https://example.org/birch/invite/")
    birch = db.scalar(select(Community).where(Community.slug == "birch"))
    assert birch.name == "Birch Grove HOA"
    assert birch.settings["base_url"] == "https://example.org/birch"
    assert float(birch.settings["chat_monthly_budget_usd"]) == 2.0
    notice = outbox[-1]
    assert notice.to == "owner@acme.example" and "Birch Grove HOA" in notice.subject
    assert "120" in notice.text and "Finding old minutes" in notice.text

    assert "link doesn" in c.get(link).text  # once only
    assert _post(c, link).status_code == 404

    # They set their password at their new address and are its first administrator.
    hoa = _at("https://example.org")
    token = invite_url.rsplit("/", 1)[1]
    assert "Birch Grove HOA" in hoa.get(f"/birch/invite/{token}").text
    accepted = hoa.post(
        f"/birch/invite/{token}",
        data={
            "full_name": "Pat Doe",
            "password": PASSWORD,
            "password_confirm": PASSWORD,
            "csrf_token": hoa.cookies.get("hoa_csrf", path="/birch"),
        },
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    assert accepted.headers["location"].startswith("/birch/")
    with for_community(birch.id), session_factory()() as bdb:
        pat = bdb.scalar(select(User))
        assert (pat.email, pat.role) == ("pat@example.com", "admin")


def test_a_new_hoa_sends_from_the_platform_until_it_has_its_own_mail(platform, db):
    db.add_all(
        [
            Community(
                id=2, slug="birch", name="Birch", settings={"base_url": "https://birch.example.org"}
            ),
            Community(
                id=3,
                slug="cedar",
                name="Cedar",
                settings={
                    "base_url": "https://cedar.example.org",
                    "email_from": "Cedar <board@cedar.example>",
                    "smtp_username": "board@cedar.example",
                },
            ),
        ]
    )
    db.commit()
    communities.clear_cache()
    assert communities.settings_for(2).email_from == "Acme Commons <hello@acme.example>"
    assert communities.settings_for(3).email_from == "Cedar <board@cedar.example>"
    assert communities.settings_for(1).email_from == base_settings().email_from


def test_the_platform_can_send_through_ses_while_hoas_keep_gmail(platform, db, monkeypatch):
    """PLATFORM_EMAIL_PROVIDER=ses: sign-up mail and new HOAs without mail of their own go
    through SES from the domain, with no Gmail login; the first community keeps Gmail."""
    from app.email.providers import SESProvider, SMTPProvider, provider_for
    from app.platform import platform_settings

    monkeypatch.setenv("EMAIL_PROVIDER", "smtp")
    monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setenv("PLATFORM_EMAIL_PROVIDER", "ses")
    monkeypatch.delenv("PLATFORM_SMTP_USERNAME", raising=False)
    monkeypatch.delenv("PLATFORM_SMTP_PASSWORD", raising=False)
    base_settings.cache_clear()
    communities.clear_cache()
    s = base_settings()
    assert s.signup_open
    assert platform_settings().email_provider == "ses"
    assert isinstance(provider_for(platform_settings()), SESProvider)
    assert s.email_provider == "smtp"
    assert isinstance(provider_for(s), SMTPProvider)

    db.add(
        Community(
            id=2, slug="birch", name="Birch", settings={"base_url": "https://birch.example.org"}
        )
    )
    db.commit()
    communities.clear_cache()
    birch = communities.settings_for(2)
    assert birch.email_provider == "ses"
    assert birch.email_from == "Acme Commons <hello@acme.example>"
    assert communities.settings_for(1).email_provider == "smtp"


def test_replies_to_the_platforms_mail_reach_its_inbox_but_not_an_hoas(platform, db, monkeypatch):
    """PLATFORM_EMAIL_REPLY_TO: replies to sign-up and access mail go to an inbox you read,
    while an HOA sending from the platform's address keeps no reply-to."""
    from app.email.providers import OutgoingEmail, _mime
    from app.platform import platform_settings

    monkeypatch.setenv("PLATFORM_EMAIL_REPLY_TO", "owner@acme.example")
    base_settings.cache_clear()
    communities.clear_cache()
    s = platform_settings()
    assert s.email_reply_to == "owner@acme.example"
    assert (
        _mime(s, OutgoingEmail(to="pat@example.org", subject="Hi", text="x"))["Reply-To"]
        == "owner@acme.example"
    )
    # A message that names its own reply-to, like a request to keep the portal, keeps it.
    own = OutgoingEmail(to="pat@example.org", subject="Hi", text="x", reply_to="lee@birch.example")
    assert _mime(s, own)["Reply-To"] == "lee@birch.example"

    db.add(Community(id=2, slug="birch", name="Birch"))
    db.commit()
    communities.clear_cache()
    birch = communities.settings_for(2)
    assert birch.email_from == "Acme Commons <hello@acme.example>"
    assert birch.email_reply_to == ""


def test_sign_up_through_gmail_still_needs_the_platforms_login(platform, monkeypatch):
    monkeypatch.setenv("EMAIL_PROVIDER", "smtp")
    monkeypatch.delenv("PLATFORM_EMAIL_PROVIDER", raising=False)
    monkeypatch.delenv("PLATFORM_SMTP_USERNAME", raising=False)
    base_settings.cache_clear()
    assert not base_settings().signup_open
    monkeypatch.setenv("PLATFORM_SMTP_USERNAME", "acmecommons@gmail.example")
    monkeypatch.setenv("PLATFORM_SMTP_PASSWORD", "abcdabcdabcdabcd")
    base_settings.cache_clear()
    assert base_settings().signup_open


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"slug": "Birch!"}, "lower-case letters"),
        ({"slug": "ab"}, "lower-case letters"),
        ({"slug": "www"}, "is taken"),
        ({"slug": "default"}, "is taken"),  # the first community's short name
        ({"email": "nope"}, "valid email"),
        ({"hoa_name": " "}, "association's name"),
        ({"homes": "lots"}, "number of homes"),
    ],
)
def test_sign_up_checks_what_it_is_given(platform, db, outbox, change, error):
    resp = _post(_at("https://example.org"), "/start", {**FORM, **change})
    assert resp.status_code == 400 and error in resp.text.replace("&#39;", "'")
    assert not outbox and db.scalar(select(SignupRequest)) is None


def test_a_robot_filling_the_hidden_field_gets_nothing(platform, db, outbox):
    resp = _post(_at("https://example.org"), "/start", {**FORM, "website": "spam"})
    assert "Check your email" in resp.text
    assert not outbox and db.scalar(select(SignupRequest)) is None


def test_sign_ups_are_limited_each_day(platform, db, monkeypatch, outbox):
    monkeypatch.setenv("SIGNUPS_PER_DAY", "2")
    base_settings.cache_clear()
    c = _at("https://example.org")
    for n in range(2):
        assert (
            _post(
                c, "/start", {**FORM, "slug": f"birch{n}a", "email": f"p{n}@example.com"}
            ).status_code
            == 200
        )
    late = _post(c, "/start", {**FORM, "slug": "birch9a", "email": "p9@example.com"})
    assert late.status_code == 400 and "try again tomorrow" in late.text
    assert len(outbox) == 2


def test_an_old_link_and_a_name_taken_meanwhile_create_nothing(platform, db, outbox):
    c = _at("https://example.org")
    _post(c, "/start", FORM)
    link = _link(outbox).removeprefix("https://example.org")
    req = db.scalar(select(SignupRequest))
    req.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    assert c.get(link).status_code == 404

    _post(c, "/start", {**FORM, "email": "other@example.com"})
    second = _link(outbox).removeprefix("https://example.org")
    db.add(
        Community(
            slug="birch", name="Someone else", settings={"base_url": "https://birch.example.org"}
        )
    )
    db.commit()
    communities.clear_cache()
    resp = _post(c, second)
    assert resp.status_code == 409 and "taken in the meantime" in resp.text
    with for_community(1):
        assert db.scalar(select(Invite)) is None
