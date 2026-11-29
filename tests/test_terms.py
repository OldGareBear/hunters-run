"""The terms pages and the "I agree" step (app/services/terms.py)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.config import base_settings
from app.models import AuditLog, SignupRequest, User
from app.permissions import Role
from app.services import terms
from tests.conftest import PASSWORD, link_from
from tests.test_signup import FORM, _at, _post
from tests.test_signup import platform as platform  # noqa: F401  (a fixture)


def _set(monkeypatch, version: str, ready: bool = True):
    monkeypatch.setenv("TERMS_VERSION", version)
    base_settings.cache_clear()
    monkeypatch.setattr(terms, "_text_ready", lambda: ready)


@pytest.fixture
def on(monkeypatch):
    _set(monkeypatch, "2026-12-01")
    yield
    base_settings.cache_clear()


def test_the_code_sets_the_version_and_off_turns_it_off(client_for, client, monkeypatch):
    monkeypatch.setenv("TERMS_VERSION", "")
    base_settings.cache_clear()
    try:
        assert terms.version() == terms.DEFAULT_VERSION
    finally:
        monkeypatch.setenv("TERMS_VERSION", "off")
        base_settings.cache_clear()
    board = client_for(Role.BOARD)
    assert not terms.on()
    assert board.get("/documents").status_code == 200
    assert client.get("/terms").status_code == 404 and client.get("/privacy").status_code == 404
    assert 'href="/terms"' not in board.get("/documents").text


def test_the_repository_ships_real_text(monkeypatch):
    terms._text_ready.cache_clear()
    try:
        assert terms._text_ready()
        for name in terms.PAGES:
            text = (terms.LEGAL_DIR / name).read_text()
            assert "[" not in text and "Lawyer" not in text, name  # no blanks or notes left
    finally:
        terms._text_ready.cache_clear()


def test_placeholder_text_keeps_it_off(monkeypatch, tmp_path, client_for):
    for name in terms.PAGES:
        (tmp_path / name).write_text("<p data-placeholder>Coming soon.</p>")
    monkeypatch.setattr(terms, "LEGAL_DIR", tmp_path)
    terms._text_ready.cache_clear()
    monkeypatch.setenv("TERMS_VERSION", "2026-12-01")
    base_settings.cache_clear()
    try:
        assert not terms._text_ready()
        assert not terms.on()
        assert client_for(Role.BOARD).get("/documents").status_code == 200
    finally:
        base_settings.cache_clear()
        terms._text_ready.cache_clear()


def test_signed_in_people_agree_once_before_going_on(client_for, db, on):
    board = client_for(Role.BOARD)
    resp = board.get("/documents?folder=x", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/agree?next=/documents%3Ffolder%3Dx"
    page = board.get("/agree?next=/documents")
    assert "Please read and agree" in page.text and 'href="/terms"' in page.text
    assert "have changed" not in page.text

    assert board.post_form("/agree", {"next": "/documents"}).status_code == 400
    resp = board.post_form("/agree", {"next": "/documents", "agree": "1"})
    assert resp.status_code == 303 and resp.headers["location"] == "/documents"
    db.expire_all()
    user = db.get(User, board.user.id)
    assert user.terms_version == "2026-12-01" and user.terms_accepted_at is not None
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "user.terms_accepted"))
    assert entry.actor_id == user.id and entry.details["version"] == "2026-12-01"
    assert board.get("/documents").status_code == 200
    assert (
        board.get("/agree?next=/documents", follow_redirects=False).headers["location"]
        == "/documents"
    )


def test_a_new_version_asks_again(client_for, db, monkeypatch, on):
    board = client_for(Role.BOARD)
    board.post_form("/agree", {"next": "/", "agree": "1"})
    assert board.get("/documents").status_code == 200
    _set(monkeypatch, "2027-03-01")
    assert board.get("/documents", follow_redirects=False).status_code == 303
    assert "have changed since you last agreed" in board.get("/agree").text


def test_the_next_page_stays_on_this_site(client_for, on):
    board = client_for(Role.BOARD)
    resp = board.post_form("/agree", {"next": "https://elsewhere.example/", "agree": "1"})
    assert resp.headers["location"] == "/"


def test_signed_out_people_can_read_the_terms(client, on):
    page = client.get("/terms")
    assert page.status_code == 200 and "Terms of Service" in page.text and "2026-12-01" in page.text
    assert 'id="user-terms"' in page.text
    assert "Limitation of liability" in page.text and "14. User Terms" in page.text
    assert "Subprocessors" in client.get("/privacy").text
    assert client.get("/privacy").status_code == 200
    assert client.get("/agree", follow_redirects=False).headers["location"].startswith("/login")
    assert 'href="/privacy"' in client.get("/login").text


def test_accepting_an_invite_means_ticking_the_box(client_for, client, outbox, db, on):
    admin = client_for(Role.ADMIN, "admin@example.com")
    admin.post_form("/agree", {"next": "/", "agree": "1"})
    admin.post_form("/admin/invites", {"email": "lee@example.com", "role": "homeowner"})
    path = link_from(outbox[-1].text)
    assert 'name="agree"' in client.get(path).text
    form = {"full_name": "Lee Doe", "password": PASSWORD, "password_confirm": PASSWORD}
    resp = client.post_form(path, form)
    assert resp.status_code == 400 and "Tick the box" in resp.text
    assert client.post_form(path, {**form, "agree": "1"}).status_code == 303
    lee = db.scalar(select(User).where(User.email == "lee@example.com"))
    assert lee.terms_version == "2026-12-01"
    assert client.get("/documents").status_code == 200  # not asked again


def test_signing_up_an_hoa_means_ticking_the_box(platform, db, outbox, on):
    c = _at("https://example.org")
    page = c.get("/start").text
    assert 'name="agree"' in page and "For my association, I agree" in page
    resp = _post(c, "/start", FORM)
    assert resp.status_code == 400 and "Tick the box" in resp.text
    assert 'value="Birch Grove HOA"' in resp.text  # what they typed stays
    assert _post(c, "/start", {**FORM, "agree": "1"}).status_code == 200
    req = db.scalar(select(SignupRequest))
    assert req.terms_version == "2026-12-01" and req.terms_accepted_at is not None
    assert c.get("/terms").status_code == 200 and 'href="/privacy"' in c.get("/").text


def test_sign_up_asks_nothing_while_off(platform):
    c = _at("https://example.org")
    assert 'name="agree"' not in c.get("/start").text
    assert c.get("/terms").status_code == 404
