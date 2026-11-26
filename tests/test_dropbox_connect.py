"""An HOA connects its own Dropbox from the Setup page (app/services/dropbox_connect.py)."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select

from app import communities
from app.config import base_settings
from app.dropbox import DropboxClient
from app.models import DocumentStoreRecord, SetupAnswer
from app.permissions import Role
from app.security.secretbox import unseal
from app.services import dropbox_connect as connect
from app.stores import secrets_context
from tests.conftest import Client


@pytest.fixture
def dropbox_app(monkeypatch):
    """The deployment has a Dropbox app; nothing here reaches Dropbox."""
    monkeypatch.setenv("DROPBOX_APP_KEY", "app-key")
    monkeypatch.setenv("DROPBOX_APP_SECRET", "app-secret")
    monkeypatch.setenv("DROPBOX_CONNECT", "true")
    base_settings.cache_clear()
    communities.clear_cache()
    monkeypatch.setattr(connect, "exchange", lambda code, base: f"refresh-for-{code}")
    monkeypatch.setattr(connect, "account", lambda token: ("Pat Doe", "777"))
    monkeypatch.setattr(
        DropboxClient, "list_folders", lambda self, path: {"/": ["Board", "Homeowners", "Old"],
                                                           "/Board": ["2026"]}.get(path, [])
    )  # fmt: skip
    import app.routes.documents as documents

    monkeypatch.setattr(documents, "_run_sync", lambda actor_id=None: None)
    yield
    base_settings.cache_clear()
    communities.clear_cache()


def _start(admin) -> tuple[str, dict]:
    resp = admin.post_form("/setup/dropbox/connect")
    assert resp.status_code == 303, resp.text
    url = urlparse(resp.headers["location"])
    return f"{url.scheme}://{url.netloc}{url.path}", {
        k: v[0] for k, v in parse_qs(url.query).items()
    }


def _finish(admin, state: str, code: str = "abc"):
    return admin.get(
        "/setup/dropbox/finish", params={"code": code, "state": state}, follow_redirects=False
    )


def test_connecting_dropbox_waits_for_the_deployments_dropbox_app(client_for):
    admin = client_for(Role.ADMIN)
    assert "Connect Dropbox" not in admin.get("/setup").text
    resp = admin.post_form("/setup/dropbox/connect")
    assert resp.headers["location"] == "/setup#documents"


def test_an_administrator_connects_dropbox_and_picks_folders(client_for, db, dropbox_app):
    admin = client_for(Role.ADMIN)
    assert "Connect Dropbox" in admin.get("/setup").text
    where, query = _start(admin)
    assert where == "https://www.dropbox.com/oauth2/authorize"
    assert query["client_id"] == "app-key" and query["token_access_type"] == "offline"
    assert query["redirect_uri"] == "http://testserver/setup/dropbox/finish"
    assert "files.content.read" in query["scope"]

    resp = _finish(admin, query["state"])
    assert resp.headers["location"] == "/setup/dropbox", resp.text
    record = db.scalar(select(DocumentStoreRecord))
    assert (record.kind, record.name, record.enabled) == ("dropbox", "Dropbox (Pat Doe)", False)
    assert record.config["namespace_id"] == "777"
    assert unseal(record.secrets, secrets_context(record.id)) == {
        "refresh_token": "refresh-for-abc"
    }
    assert b"refresh-for-abc" not in record.secrets.encode()

    page = admin.get("/setup/dropbox").text
    for name in ("Board", "Homeowners", "Old"):
        assert f'value="{name}"' in page
    assert "2026" in admin.get("/setup/dropbox", params={"path": "/Board"}).text

    resp = admin.post_form(
        "/setup/dropbox",
        {
            "root": "/",
            "folder": ["Board", "Homeowners", "Old"],
            "audience-0": "board",
            "audience-1": "everyone",
            "audience-2": "",
            "can_add": "1",
        },
    )
    assert resp.status_code == 303 and resp.headers["location"] == "/documents"
    db.expire_all()
    record = db.get(DocumentStoreRecord, record.id)
    assert record.enabled and record.config["can_add"] == "true"
    assert json.loads(record.config["folder_roles"]) == {
        "Board": ["board", "management"],
        "Homeowners": ["board", "homeowner", "management"],
    }
    assert db.scalar(select(SetupAnswer.answer).where(SetupAnswer.key == "documents")) == (
        "In Dropbox, in /."
    )
    # Picking again shows what was chosen; disconnecting stops reading it.
    assert 'value="everyone" selected' in admin.get("/setup/dropbox").text
    admin.post_form("/setup/dropbox/disconnect")
    db.expire_all()
    assert not db.get(DocumentStoreRecord, record.id).enabled


def test_picking_no_folder_shares_nothing(client_for, db, dropbox_app):
    admin = client_for(Role.ADMIN)
    _finish(admin, _start(admin)[1]["state"])
    resp = admin.post_form("/setup/dropbox", {"root": "/", "folder": ["Board"], "audience-0": ""})
    assert resp.headers["location"] == "/setup/dropbox?path=/"
    assert not db.scalar(select(DocumentStoreRecord)).enabled


def test_only_the_person_who_started_it_finishes_it(client_for, db, dropbox_app):
    admin, other = client_for(Role.ADMIN), client_for(Role.ADMIN, "other@example.com")
    state = _start(admin)[1]["state"]
    assert _finish(other, state).headers["location"] == "/setup#documents"  # not theirs
    fresh = Client(admin.app)
    fresh.cookies.update({k: v for k, v in admin.cookies.items() if k != connect.NONCE_COOKIE})
    assert _finish(fresh, state).headers["location"] == "/setup#documents"  # another browser
    assert _finish(admin, "made-up").headers["location"] == "/setup#documents"
    assert db.scalar(select(DocumentStoreRecord)) is None
    assert client_for(Role.BOARD).post_form("/setup/dropbox/connect").status_code == 403


def test_with_a_web_domain_dropbox_returns_through_the_platform(monkeypatch, db, dropbox_app):
    from app.main import create_app

    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    base_settings.cache_clear()
    communities.clear_cache()
    assert connect.redirect_uri("https://birch.example.org") == (
        "https://example.org/dropbox/callback"
    )
    from app.models import User

    state = connect.start(User(id=5), 1, "https://birch.example.org")[0]
    state = parse_qs(urlparse(state).query)["state"][0]
    platform = Client(create_app(), base_url="https://example.org")
    resp = platform.get(
        "/dropbox/callback", params={"code": "abc", "state": state}, follow_redirects=False
    )
    assert resp.status_code == 303
    target = urlparse(resp.headers["location"])
    assert target.path == "/setup/dropbox/finish"
    assert f"{target.scheme}://{target.netloc}" == communities.settings_for(1).base_url.rstrip("/")
    assert parse_qs(target.query) == {"code": ["abc"], "state": [state]}
    bad = platform.get("/dropbox/callback", params={"code": "abc", "state": "x"})
    assert bad.status_code == 400


def test_the_client_lists_only_folders_directly_inside():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 14400})
        body = json.loads(request.content or b"{}")
        if request.url.path.endswith("/list_folder"):
            assert body["recursive"] is False and body["path"] == "/HOA"
            return httpx.Response(200, json={
                "entries": [{".tag": "folder", "name": "Board"}, {".tag": "file", "name": "a.pdf"}],
                "has_more": True, "cursor": "c1",
            })  # fmt: skip
        return httpx.Response(200, json={
            "entries": [{".tag": "folder", "name": "Archive"}], "has_more": False,
        })  # fmt: skip

    client = DropboxClient(
        app_key="k", app_secret="s", refresh_token="r", transport=httpx.MockTransport(handler)
    )
    assert client.list_folders("/HOA/") == ["Board", "Archive"]
