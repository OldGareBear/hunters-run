"""Each community's own settings, and which community a web address belongs to."""

from __future__ import annotations

import sys

import pytest
from sqlalchemy import select

from app import cli, communities
from app.config import base_settings, get_settings
from app.models import Community
from app.tenancy import for_community
from tests.conftest import Client

OAK = "https://oakhill.example.org"


@pytest.fixture
def oak(db):
    db.add(
        Community(
            id=2,
            slug="oak-hill",
            name="Oak Hill HOA",
            settings={
                "base_url": OAK,
                "hoa_timezone": "America/Chicago",
                "chat_monthly_budget_usd": "3",
                # A setting the portal no longer reads, left on the row: ignored.
                "management_notify_emails": "office@oak.example",
            },
        )
    )
    db.commit()
    communities.clear_cache()


def test_the_first_community_uses_the_deployments_settings():
    assert get_settings() is base_settings()


def test_a_community_overrides_only_its_own_settings(oak):
    with for_community(2):
        s = get_settings()
        assert s.hoa_name == "Oak Hill HOA"  # its name
        assert (s.base_url, s.hoa_timezone) == (OAK, "America/Chicago")
        assert s.chat_monthly_budget_usd == 3.0
        assert not hasattr(s, "management_notify_emails")
        assert s.secret_key == base_settings().secret_key  # the rest is inherited
    assert get_settings().hoa_timezone == base_settings().hoa_timezone
    assert get_settings().base_url == "http://testserver"


def test_only_community_settings_can_be_set():
    with pytest.raises(ValueError, match="use KEY=VALUE"):
        communities.parse_setting("SECRET_KEY=x")
    with pytest.raises(ValueError, match="not a community setting"):
        communities.with_overrides(base_settings(), {"database_url": "sqlite://"})


def _app_at(base_url):
    from app.main import create_app

    c = Client(create_app(), base_url=base_url)
    c.__enter__()
    return c


def test_the_web_address_picks_the_community(oak):
    page = _app_at(OAK).get("/login").text
    assert "Oak Hill HOA" in page
    first = _app_at("http://testserver").get("/login").text
    assert "Oak Hill HOA" not in first and base_settings().hoa_name in first
    # An address no community has is the first community's.
    assert "Oak Hill HOA" not in _app_at("http://elsewhere.example").get("/login").text


def _cli(*args):
    old = sys.argv
    sys.argv = ["python -m app.cli", *args]
    try:
        cli.main()
    finally:
        sys.argv = old


def test_adding_and_changing_a_community_from_the_command_line(db, capsys):
    _cli("add-community", "pine-ridge", "Pine Ridge", "BASE_URL=https://pine.example.org")
    assert "Added community" in capsys.readouterr().out
    _cli("set-community", "pine-ridge", "HOA_TIMEZONE=America/Denver")
    row = db.scalar(select(Community).where(Community.slug == "pine-ridge"))
    db.refresh(row)
    assert row.settings == {
        "base_url": "https://pine.example.org",
        "hoa_timezone": "America/Denver",
    }
    with for_community(row.id):
        assert get_settings().hoa_timezone == "America/Denver"
    assert communities.community_for_host("pine.example.org") == row.id

    with pytest.raises(SystemExit, match="isn't a known time zone"):
        _cli("set-community", "pine-ridge", "HOA_TIMEZONE=Mars/Olympus")
    with pytest.raises(SystemExit, match="already uses pine.example.org"):
        _cli("add-community", "pine-two", "Pine Two", "BASE_URL=https://pine.example.org/")
    with pytest.raises(SystemExit, match="deployment's own address"):
        _cli("add-community", "same", "Same", "BASE_URL=http://testserver")
    with pytest.raises(SystemExit, match="one of"):
        _cli("set-community", "pine-ridge", "SMTP_PASSWORD=x")


def test_commands_run_in_the_community_named(db, oak, capsys, monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_communities", lambda _a: seen.append(get_settings().hoa_name))
    _cli("--community", "oak-hill", "communities")
    _cli("communities")
    assert seen == ["Oak Hill HOA", base_settings().hoa_name]
    with pytest.raises(SystemExit, match="No community called"):
        _cli("--community", "nope", "communities")


@pytest.fixture
def web_domain(monkeypatch):
    """The deployment serves every name under example.org (WEB_DOMAIN)."""
    s = base_settings().model_copy(update={"web_domain": "example.org"})
    monkeypatch.setattr(communities, "base_settings", lambda: s)
    communities.clear_cache()
    yield s
    communities.clear_cache()


def test_an_unused_name_under_the_web_domain_is_not_found(oak, web_domain):
    assert "Oak Hill HOA" in _app_at(OAK).get("/login").text
    gone = _app_at("https://typo.example.org").get("/login")
    assert gone.status_code == 404 and "No community uses this address" in gone.text
    assert _app_at("https://example.org").get("/healthz").status_code == 404
    # Addresses outside the domain (the execute-api one) are still the first community's.
    assert communities.community_for_host("abc.execute-api.us-east-1.amazonaws.com") == 1


def test_the_first_community_can_have_its_own_name(db, web_domain, capsys):
    _cli("add-community", "pine", "Pine", "BASE_URL=https://pine.example.org")
    _cli("set-community", "default", "BASE_URL=https://first.example.org")
    communities.clear_cache()
    pine = db.scalar(select(Community).where(Community.slug == "pine"))
    assert communities.community_for_host("first.example.org") == 1
    assert communities.community_for_host("pine.example.org") == pine.id
    with pytest.raises(SystemExit, match="already uses first.example.org"):
        _cli("add-community", "pine-two", "Pine Two", "BASE_URL=https://first.example.org")
    with pytest.raises(SystemExit, match="already uses pine.example.org"):
        _cli("set-community", "default", "BASE_URL=https://pine.example.org")


@pytest.mark.parametrize(
    "url", ["https://a.b.example.org", "http://pine.example.org", "https://example.org"]
)
def test_a_name_under_the_web_domain_is_one_level_deep_and_https(db, web_domain, url):
    with pytest.raises(SystemExit, match="one name deep"):
        _cli("add-community", "pine", "Pine", f"BASE_URL={url}")
