"""An HOA whose address is a path on the platform's domain, like https://example.org/birch.

app/main.py serves it there as if at its own host, and puts the path back on its links,
redirects and cookies. HOAs with a name of their own (https://oak.example.org) keep it.
"""

from __future__ import annotations

import sys

import pytest
from sqlalchemy import select

from app import cli, communities
from app.config import base_settings
from app.main import _cookie, _location, _own_cookies
from app.models import Community, User
from app.permissions import Role
from app.security.passwords import hash_password
from app.tenancy import for_community
from tests.conftest import PASSWORD, Client


@pytest.fixture
def domain(monkeypatch):
    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    monkeypatch.setenv("SIGNUP_BY_REQUEST", "false")
    base_settings.cache_clear()
    communities.clear_cache()
    yield base_settings()
    base_settings.cache_clear()
    communities.clear_cache()


@pytest.fixture
def birch(db, domain):
    db.add_all(
        [
            Community(id=2, slug="birch", name="Birch HOA", settings={"base_url": "https://example.org/birch"}),
            Community(id=3, slug="oak", name="Oak HOA", settings={"base_url": "https://oak.example.org"}),
        ]
    )  # fmt: skip
    db.commit()
    communities.clear_cache()
    with for_community(2):
        db.add(
            User(
                email="pat@birch.example",
                full_name="Pat Doe",
                role=Role.ADMIN.value,
                password_hash=hash_password(PASSWORD),
                is_active=True,
            )
        )
        db.commit()


def _at(url: str) -> Client:
    from app.main import create_app

    c = Client(create_app(), base_url=url)
    c.__enter__()
    return c


def _csrf(c: Client, path: str = "/birch") -> str:
    token = c.cookies.get("hoa_csrf", path=path)
    if not token:
        c.get(f"{path}/login")
        token = c.cookies.get("hoa_csrf", path=path)
    return token


def _sign_in(c: Client):
    return c.post(
        "/birch/login",
        data={"email": "pat@birch.example", "password": PASSWORD, "csrf_token": _csrf(c)},
        follow_redirects=False,
    )


def test_an_hoa_answers_at_its_path_on_the_domain(birch):
    c = _at("https://example.org")
    page = c.get("/birch/login")
    assert page.status_code == 200 and "Birch HOA" in page.text
    # Its links, forms and files all name its path.
    assert 'action="/birch/login"' in page.text
    assert 'href="/static/' not in page.text and 'href="/birch/static/' in page.text
    assert c.get("/birch/static/app.css").status_code == 200
    # Its address alone goes to its home page; a sign-in comes first.
    home = c.get("/birch", follow_redirects=False)
    assert (home.status_code, home.headers["location"]) == (308, "/birch/")
    assert c.get("/birch/", follow_redirects=False).headers["location"].startswith("/birch/login")
    # The platform's own pages are still the platform's.
    assert "Birch HOA" not in c.get("/start").text
    assert c.get("/nobody/login").status_code == 404


def test_signing_in_at_a_path_keeps_the_cookies_to_that_path(birch):
    c = _at("https://example.org")
    done = _sign_in(c)
    assert done.status_code == 303 and done.headers["location"].startswith("/birch/")
    paths = {cookie.name: cookie.path for cookie in c.cookies.jar}
    assert paths["hoa_session"] == "/birch" and paths["hoa_csrf"] == "/birch"
    page = c.get("/birch/documents")
    assert page.status_code == 200 and 'aria-current="page"' in page.text
    assert 'href="/birch/documents"' in page.text
    # The session is Birch's alone: the platform and other HOAs never see it.
    assert c.get("/start").request.headers.get("cookie", "").count("hoa_session") == 0


def test_an_hoa_with_its_own_name_still_answers_there(birch):
    page = _at("https://oak.example.org").get("/login")
    assert page.status_code == 200 and "Oak HOA" in page.text
    assert 'action="/login"' in page.text  # nothing to put back
    assert _at("https://example.org").get("/oak/login").status_code == 404
    assert _at("https://birch.example.org").get("/login").status_code == 404


def test_what_goes_out_names_the_path():
    pre = b"/birch"
    assert _location(b"/login?next=/documents", pre) == b"/birch/login?next=/documents"
    assert _location(b"https://example.org/start", pre) == b"https://example.org/start"
    assert _location(b"//elsewhere.example/x", pre) == b"//elsewhere.example/x"
    assert _cookie(b"hoa_csrf=x; HttpOnly; Path=/; SameSite=lax", pre) == (
        b"hoa_csrf=x; HttpOnly; Path=/birch; SameSite=lax"
    )
    assert _cookie(b"hoa_flash=x; HttpOnly", pre) == b"hoa_flash=x; HttpOnly; Path=/birch"
    # Its own cookie (the longer path, sent first) wins over the platform's.
    assert _own_cookies(b"hoa_csrf=mine; hoa_csrf=platform; other=1") == (b"hoa_csrf=mine; other=1")


def test_a_path_lookup_needs_the_whole_name(birch):
    assert communities.community_at("example.org", "/birch") == (2, "/birch")
    assert communities.community_at("example.org", "/Birch/login") == (2, "/birch")
    assert communities.community_at("example.org", "/birchwood/login") is None
    assert communities.community_at("oak.example.org", "/birch") is None
    assert communities.community_for_host("example.org") is None  # not a host of its own


def _cli(*args):
    old = sys.argv
    sys.argv = ["python -m app.cli", *args]
    try:
        cli.main()
    finally:
        sys.argv = old


def test_a_path_address_is_one_name_on_the_domain(db, domain):
    _cli("add-community", "pine", "Pine", "BASE_URL=https://example.org/pine")
    communities.clear_cache()
    pine = db.scalar(select(Community).where(Community.slug == "pine"))
    assert communities.community_at("example.org", "/pine/login") == (pine.id, "/pine")
    with pytest.raises(SystemExit, match="already uses example.org/pine"):
        _cli("add-community", "pine-two", "Pine Two", "BASE_URL=https://example.org/pine/")
    for url in (
        "https://example.org/a/b",
        "http://example.org/cedar",
        "https://cedar.example.org/x",
        "https://example.org/terms",  # one of the platform's own pages
        "https://elsewhere.example/cedar",
    ):
        with pytest.raises(SystemExit, match="one name deep"):
            _cli("add-community", "cedar", "Cedar", f"BASE_URL={url}")


def test_every_platform_page_is_a_name_no_hoa_can_take():
    from app.platform import RESERVED, create_platform_app

    for route in create_platform_app().routes:
        first = getattr(route, "path", "").strip("/").split("/")[0]
        if first and "." not in first:
            assert first in RESERVED, first


def test_a_new_hoa_is_offered_a_free_name_from_its_own(db, domain):
    from app import access

    assert access.free_slug(db, "Birch Grove HOA") == "birch-grove"
    db.add(Community(slug="birch-grove", name="Birch Grove", settings={}))
    db.commit()
    assert access.free_slug(db, "Birch Grove HOA") == "birch-grove-2"
    assert access.free_slug(db, "Terms") == "terms-2"  # the platform's page stays its own
