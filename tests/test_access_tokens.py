"""Personal access tokens: a person makes one on their account page, a program presents
it as a bearer token, and it acts as that person in that community only."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from sqlalchemy import select
from starlette.requests import Request

from app import db as app_db
from app.db import utcnow
from app.models import AccessToken, AuditLog, Community
from app.permissions import Role
from app.security.auth import TokenRejected, require_token_user
from app.services import access_tokens as svc
from app.tenancy import for_community
from app.usecases import access_tokens as tokens
from app.usecases.base import Actor, NotFound, UseCaseError


def _request(token: str = "", scheme: str = "Bearer") -> Request:
    headers = [(b"authorization", f"{scheme} {token}".encode())] if token else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})


def _user_for(db, token: str):
    return require_token_user(_request(token), db)


@pytest.fixture
def owner(make_user):
    return make_user(Role.HOMEOWNER, "owner@example.com")


def test_a_token_acts_as_its_owner_and_only_its_hash_is_kept(db, owner):
    made = tokens.create(db, Actor(owner), name="Claude on my laptop", days=90)
    assert made.secret.startswith(svc.PREFIX) and made.secret.startswith(made.token.prefix)
    row = db.get(AccessToken, made.token.id)
    assert made.secret not in (row.token_hash, row.prefix) and row.scope == "read"
    assert _user_for(db, made.secret).id == owner.id
    assert db.get(AccessToken, made.token.id).last_used_at is not None
    assert [t.name for t in tokens.mine(db, Actor(owner))] == ["Claude on my laptop"]
    logged = db.scalar(select(AuditLog).where(AuditLog.action == "access_token.created"))
    assert made.secret not in str(logged.details)


@pytest.mark.parametrize(
    ("name", "days", "message"),
    [
        ("  ", 90, "Give the token a name"),
        ("x", 7, "Choose how long"),
        ("x", 3650, "Choose how long"),
    ],
)
def test_a_token_needs_a_name_and_a_set_lifetime(db, owner, name, days, message):
    with pytest.raises(UseCaseError) as exc:
        tokens.create(db, Actor(owner), name=name, days=days)
    assert message in exc.value.message


def test_ten_working_tokens_at_most(db, owner):
    for i in range(svc.MAX_ACTIVE):
        tokens.create(db, Actor(owner), name=f"t{i}", days=30)
    with pytest.raises(UseCaseError):
        tokens.create(db, Actor(owner), name="one more", days=30)


def test_revoked_expired_and_deactivated_tokens_stop_working(db, owner, make_user):
    revoked = tokens.create(db, Actor(owner), name="a", days=30)
    expired = tokens.create(db, Actor(owner), name="b", days=30)
    tokens.revoke(db, Actor(owner), revoked.token.id)
    db.get(AccessToken, expired.token.id).expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    for made in (revoked, expired):
        with pytest.raises(TokenRejected) as exc:
            _user_for(db, made.secret)
        assert exc.value.status == 401
        assert exc.value.challenge.endswith(', error="invalid_token"')
    assert tokens.mine(db, Actor(owner)) == ()

    other = make_user(Role.BOARD, "board@example.com")
    theirs = tokens.create(db, Actor(other), name="c", days=30)
    with pytest.raises(NotFound):  # someone else's token can't be revoked
        tokens.revoke(db, Actor(owner), theirs.token.id)
    other.is_active = False
    db.commit()
    with pytest.raises(TokenRejected):
        _user_for(db, theirs.secret)


def test_no_token_or_a_wrong_one_is_refused(db, owner):
    for request in (_request(), _request("hoa_pat_nonsense"), _request("abc", scheme="Basic")):
        with pytest.raises(TokenRejected) as exc:
            require_token_user(request, db)
        assert exc.value.status == 401
    with pytest.raises(TokenRejected) as exc:
        require_token_user(_request(), db)
    assert exc.value.challenge.startswith('Bearer resource_metadata="')
    assert "invalid_token" not in exc.value.challenge


def test_a_token_works_only_in_its_own_community(db, owner):
    made = tokens.create(db, Actor(owner), name="home", days=30)
    elsewhere = Community(slug="elsewhere", name="Elsewhere")
    db.add(elsewhere)
    db.commit()
    with for_community(elsewhere.id):
        s = app_db.session_factory()()
        try:
            assert svc.authenticate(s, made.secret) is None
        finally:
            s.close()
    assert svc.authenticate(db, made.secret) is not None


def test_account_page_shows_a_new_token_once(client_for, db):
    client = client_for(Role.HOMEOWNER, "page@example.com")
    resp = client.post_form("/account/tokens", {"name": "Claude", "days": "30"})
    assert resp.status_code == 200
    secret = re.search(r"hoa_pat_[\w-]+", resp.text).group(0)
    assert f'http://testserver/mcp --header "Authorization: Bearer {secret}"' in resp.text
    page = client.get("/account").text
    assert "Claude" in page and secret not in page and secret[:12] in page

    token_id = db.scalar(select(AccessToken.id).where(AccessToken.name == "Claude"))
    resp = client.post_form(f"/account/tokens/{token_id}/revoke")
    assert resp.status_code == 303
    assert svc.authenticate(db, secret) is None

    resp = client.post_form("/account/tokens", {"name": "", "days": "30"})
    assert resp.status_code == 400 and "Give the token a name" in resp.text
