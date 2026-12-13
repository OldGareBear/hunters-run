"""The Dogstorm Easter egg: a public game page at the platform's own address."""

from __future__ import annotations

import base64
import hashlib
import re

import pytest
from starlette.testclient import TestClient as Client

from app import communities
from app.config import base_settings
from app.platform import RESERVED
from app.routes import dogstorm


@pytest.fixture
def platform(monkeypatch):
    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    base_settings.cache_clear()
    communities.clear_cache()
    yield
    base_settings.cache_clear()
    communities.clear_cache()


def _at(url: str) -> Client:
    from app.main import create_app

    return Client(create_app(), base_url=url)


@pytest.mark.parametrize("path", ["/dogstorm", "/dogstorm/"])
def test_anyone_can_open_the_game_without_signing_in(platform, path):
    resp = _at("https://example.org").get(path, follow_redirects=False)
    assert resp.status_code == 200
    assert "<title>Dogstorm</title>" in resp.text
    assert "set-cookie" not in resp.headers  # no session, no CSRF token


def test_only_the_games_own_script_may_run(platform):
    resp = _at("https://example.org").get("/dogstorm")
    csp = resp.headers["content-security-policy"]
    script = re.search(r"<script>(.*?)</script>", resp.text, re.S).group(1)
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}';" in csp
    assert "'unsafe-inline' https://fonts" in csp and "script-src 'unsafe-inline'" not in csp
    assert "frame-ancestors 'none'" in csp and "connect-src 'self';" in csp


def test_no_community_can_take_the_address():
    assert "dogstorm" in RESERVED


def test_the_page_ships_with_the_app():
    html, _ = dogstorm.page()
    assert "Dogstorm" in html and "Godstorm" not in html
