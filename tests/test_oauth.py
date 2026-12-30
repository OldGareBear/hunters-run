"""Sign-in for apps (OAuth 2.1 with PKCE): an app like Claude finds where to sign in,
registers, the person approves it, and the app trades the code for tokens that work at
/mcp, until the person disconnects it."""

from __future__ import annotations

import base64
import hashlib
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from app.db import utcnow
from app.models import AuditLog, OAuthCode, OAuthGrant, OAuthToken
from app.permissions import Role
from app.services import oauth

CLAUDE = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=")


def _register(client, **meta):
    body = {
        "client_name": "Claude",
        "redirect_uris": [CLAUDE],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        **meta,
    }
    resp = client.post("/oauth/register", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _authorize_params(client_id: str, **extra) -> dict:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLAUDE,
        "state": "xyz",
        "code_challenge": CHALLENGE.decode(),
        "code_challenge_method": "S256",
        "scope": "read offline_access",
        "resource": "http://testserver/mcp",
        **extra,
    }


def _approve(person, client_id: str, decision: str = "allow", **extra) -> dict:
    params = _authorize_params(client_id, **extra)
    page = person.get("/oauth/authorize", params=params, follow_redirects=False)
    assert page.status_code == 200, page.text
    form = {k: v for k, v in params.items() if k not in ("response_type", "code_challenge_method")}
    resp = person.post_form("/oauth/authorize", {**form, "decision": decision})
    assert resp.status_code == 303
    target = urlsplit(resp.headers["location"])
    return {k: v[0] for k, v in parse_qs(target.query).items()} | {
        "_to": f"{target.scheme}://{target.netloc}{target.path}"
    }


def _tokens(client, client_id: str, code: str, verifier: str = VERIFIER, **extra):
    return client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLAUDE,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": "http://testserver/mcp",
            **extra,
        },
    )


def _ping(client, token: str):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.fixture
def connected(client, client_for):
    """A homeowner who approved Claude, and the tokens Claude got."""
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    answer = _approve(person, app["client_id"])
    resp = _tokens(client, app["client_id"], answer["code"])
    assert resp.status_code == 200, resp.text
    return person, app, resp.json()


# --- Discovery -------------------------------------------------------------------------


def test_an_app_finds_where_to_sign_in(client):
    resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 401
    meta_url = resp.headers["www-authenticate"].split('resource_metadata="')[1].split('"')[0]
    resource = client.get(urlsplit(meta_url).path).json()
    assert resource["resource"] == "http://testserver/mcp"
    assert resource["authorization_servers"] == ["http://testserver"]
    assert client.get("/.well-known/oauth-protected-resource").json() == resource

    server = client.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == "http://testserver"
    assert server["registration_endpoint"] == "http://testserver/oauth/register"
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert "none" in server["token_endpoint_auth_methods_supported"]
    assert "offline_access" in server["scopes_supported"]
    # A Client ID Metadata Document is not offered, so apps register instead.
    assert "client_id_metadata_document_supported" not in server
    assert client.get("/.well-known/openid-configuration").json() == server


# --- Registering -----------------------------------------------------------------------


def test_registering_names_the_app_and_where_it_may_be_sent(client):
    app = _register(client)
    assert app["client_name"] == "Claude"
    assert app["redirect_uris"] == [CLAUDE]
    assert "client_secret" not in app  # a public app proves itself with PKCE

    with_secret = _register(client, token_endpoint_auth_method="client_secret_post")
    assert len(with_secret["client_secret"]) > 30


@pytest.mark.parametrize(
    "meta",
    [
        {"redirect_uris": ["http://evil.example/cb"]},  # plain http off this computer
        {"redirect_uris": ["https://claude.ai/cb#frag"]},
        {"redirect_uris": []},
        {"redirect_uris": "https://claude.ai/cb"},
        {"token_endpoint_auth_method": "private_key_jwt"},
        {"grant_types": ["client_credentials"]},
        {"response_types": ["token"]},
    ],
)
def test_a_bad_registration_is_refused(client, meta):
    body = {"client_name": "x", "redirect_uris": [CLAUDE], "token_endpoint_auth_method": "none"}
    resp = client.post("/oauth/register", json=body | meta)
    assert resp.status_code == 400
    assert resp.json()["error"] in ("invalid_redirect_uri", "invalid_client_metadata")


def test_registrations_nobody_approved_are_cleared(client, db):
    stale = _register(client)
    found = oauth.find_client(db, stale["client_id"])
    found.created_at = utcnow() - timedelta(days=2)
    db.commit()
    _register(client)
    db.expire_all()
    assert oauth.find_client(db, stale["client_id"]) is None


# --- Approving -------------------------------------------------------------------------


def test_signing_in_first_comes_back_to_the_consent_page(client):
    app = _register(client)
    resp = client.get(
        "/oauth/authorize", params=_authorize_params(app["client_id"]), follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login?next=%2Foauth%2Fauthorize%3F")


def test_the_consent_page_says_what_the_app_can_read_and_where_it_goes(client, client_for):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    page = person.get("/oauth/authorize", params=_authorize_params(app["client_id"]))
    assert "Let Claude read the portal as you?" in page.text
    assert "claude.ai" in page.text
    assert "can't change anything" in page.text
    assert "duties coming due" not in page.text  # a homeowner can't see duties


def test_approving_hands_the_app_a_code_and_tokens_that_work(connected, client, db):
    person, app, tokens = connected
    assert tokens["access_token"].startswith(oauth.ACCESS_PREFIX)
    assert tokens["refresh_token"].startswith(oauth.REFRESH_PREFIX)
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600
    assert tokens["scope"] == "read"
    assert _ping(client, tokens["access_token"]).status_code == 200
    # Only hashes are kept.
    stored = {t.token_hash for t in db.query(OAuthToken)}
    assert tokens["access_token"] not in stored and len(stored) == 2
    actions = {a.action for a in db.query(AuditLog)}
    assert {"oauth.client_registered", "oauth.approved"} <= actions


def test_the_code_goes_back_with_the_state_and_issuer(client, client_for):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    answer = _approve(person, app["client_id"])
    assert answer["_to"] == CLAUDE
    assert answer["state"] == "xyz"
    assert answer["iss"] == "http://testserver"
    assert len(answer["code"]) > 30


def test_saying_no_tells_the_app_so(client, client_for, db):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    answer = _approve(person, app["client_id"], decision="deny")
    assert answer["error"] == "access_denied" and answer["state"] == "xyz"
    assert db.query(OAuthGrant).count() == 0


def test_an_address_the_app_never_registered_is_shown_not_followed(client, client_for):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    for params in (
        _authorize_params(app["client_id"], redirect_uri="https://evil.example/cb"),
        _authorize_params("no-such-app"),
    ):
        resp = person.get("/oauth/authorize", params=params, follow_redirects=False)
        assert resp.status_code == 400
        assert "location" not in resp.headers


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge": ""}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"scope": "admin"}, "invalid_scope"),
        ({"resource": "https://other.example/mcp"}, "invalid_target"),
    ],
)
def test_other_problems_go_back_to_the_app(client, client_for, extra, error):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    resp = person.get(
        "/oauth/authorize",
        params=_authorize_params(app["client_id"], **extra),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    query = parse_qs(urlsplit(resp.headers["location"]).query)
    assert query["error"] == [error] and query["state"] == ["xyz"]


def test_an_app_on_this_computer_may_use_any_port(client, client_for):
    person = client_for(Role.HOMEOWNER)
    app = _register(client, redirect_uris=["http://localhost/callback"])
    params = _authorize_params(app["client_id"], redirect_uri="http://localhost:3118/callback")
    page = person.get("/oauth/authorize", params=params)
    assert page.status_code == 200 and "your own computer" in page.text
    bad = _authorize_params(app["client_id"], redirect_uri="http://localhost:3118/other")
    assert person.get("/oauth/authorize", params=bad, follow_redirects=False).status_code == 400


def test_the_consent_form_needs_its_csrf_token(client, client_for):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    form = _authorize_params(app["client_id"]) | {"decision": "allow"}
    resp = person.post("/oauth/authorize", data=form, follow_redirects=False)
    assert resp.status_code == 403


# --- Tokens ----------------------------------------------------------------------------


def test_the_code_needs_the_right_verifier_and_works_once(client, client_for, db):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    code = _approve(person, app["client_id"])["code"]
    wrong = _tokens(client, app["client_id"], code, verifier="w" * 50)
    assert wrong.status_code == 400 and wrong.json()["error"] == "invalid_grant"
    # The failed try used it up, so the right verifier is now too late.
    assert _tokens(client, app["client_id"], code).json()["error"] == "invalid_grant"


def test_a_code_used_twice_ends_what_it_started(client, client_for):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    code = _approve(person, app["client_id"])["code"]
    first = _tokens(client, app["client_id"], code).json()
    again = _tokens(client, app["client_id"], code)
    assert again.json()["error"] == "invalid_grant"
    assert _ping(client, first["access_token"]).status_code == 401


def test_an_expired_code_or_another_apps_code_is_refused(client, client_for, db):
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    other = _register(client, client_name="Other")
    code = _approve(person, app["client_id"])["code"]
    assert _tokens(client, other["client_id"], code).json()["error"] == "invalid_grant"
    db.query(OAuthCode).update({"expires_at": utcnow() - timedelta(seconds=1)})
    db.commit()
    assert _tokens(client, app["client_id"], code).json()["error"] == "invalid_grant"
    assert _tokens(client, "nobody", code).status_code == 401


def test_a_refresh_hands_back_a_new_pair_and_works_once(connected, client):
    person, app, tokens = connected
    data = {"grant_type": "refresh_token", "client_id": app["client_id"]}
    fresh = client.post("/oauth/token", data=data | {"refresh_token": tokens["refresh_token"]})
    assert fresh.status_code == 200, fresh.text
    fresh = fresh.json()
    assert fresh["refresh_token"] != tokens["refresh_token"]
    assert _ping(client, fresh["access_token"]).status_code == 200

    # The old refresh token used again means a copy is out there: the app is cut off.
    again = client.post("/oauth/token", data=data | {"refresh_token": tokens["refresh_token"]})
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    assert _ping(client, fresh["access_token"]).status_code == 401


def test_an_app_with_a_secret_must_send_it(client, client_for):
    person = client_for(Role.HOMEOWNER)
    app = _register(client, token_endpoint_auth_method="client_secret_basic")
    code = _approve(person, app["client_id"])["code"]
    without = _tokens(client, app["client_id"], code)
    assert without.status_code == 401 and without.json()["error"] == "invalid_client"
    basic = base64.b64encode(f"{app['client_id']}:{app['client_secret']}".encode()).decode()
    code = _approve(person, app["client_id"])["code"]
    resp = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLAUDE,
            "code_verifier": VERIFIER,
        },
        headers={"Authorization": f"Basic {basic}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"


def test_unknown_grant_types_are_refused(client):
    app = _register(client)
    resp = client.post(
        "/oauth/token", data={"grant_type": "client_credentials", "client_id": app["client_id"]}
    )
    assert resp.json()["error"] == "unsupported_grant_type"


# --- Ending access ---------------------------------------------------------------------


def test_disconnecting_on_the_account_page_cuts_the_app_off(connected, client, db):
    person, app, tokens = connected
    page = person.get("/account")
    assert "Connected apps" in page.text and "Claude" in page.text
    grant = db.query(OAuthGrant).one()
    resp = person.post_form(f"/account/apps/{grant.id}/disconnect")
    assert resp.status_code == 303
    assert _ping(client, tokens["access_token"]).status_code == 401
    refresh = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": app["client_id"],
            "refresh_token": tokens["refresh_token"],
        },
    )
    assert refresh.json()["error"] == "invalid_grant"
    assert "No apps connected yet." in person.get("/account").text


def test_someone_else_cant_disconnect_your_app(connected, client_for, db):
    grant = db.query(OAuthGrant).one()
    stranger = client_for(Role.BOARD)
    assert stranger.post_form(f"/account/apps/{grant.id}/disconnect").status_code == 404


def test_the_app_can_give_up_its_tokens(connected, client):
    person, app, tokens = connected
    resp = client.post(
        "/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": app["client_id"]}
    )
    assert resp.status_code == 200
    assert _ping(client, tokens["access_token"]).status_code == 401


def test_a_deactivated_person_or_an_expired_token_is_refused(connected, client, db):
    person, app, tokens = connected
    db.query(OAuthToken).filter_by(kind="access").update(
        {"expires_at": utcnow() - timedelta(seconds=1)}
    )
    db.commit()
    assert _ping(client, tokens["access_token"]).status_code == 401
    person.user.is_active = False
    db.merge(person.user)
    db.commit()
    data = {
        "grant_type": "refresh_token",
        "client_id": app["client_id"],
        "refresh_token": tokens["refresh_token"],
    }
    assert client.post("/oauth/token", data=data).json()["error"] == "invalid_grant"


# --- The browser follows Allow back to the app ------------------------------------------


def test_the_consent_page_lets_its_form_end_at_the_app(client, client_for):
    # Browsers apply form-action to the redirect a form's answer makes. With only 'self'
    # there, Allow stopped at the 303 back to Claude and the page seemed to hang.
    person = client_for(Role.HOMEOWNER)
    app = _register(client)
    page = person.get("/oauth/authorize", params=_authorize_params(app["client_id"]))
    policy = page.headers["content-security-policy"]
    assert "form-action 'self' https://claude.ai;" in policy + ";"
    assert "script-src 'self'" in policy and "frame-ancestors 'none'" in policy

    local = _register(client, redirect_uris=["http://127.0.0.1/callback"])
    params = _authorize_params(local["client_id"], redirect_uri="http://127.0.0.1:3118/callback")
    policy = person.get("/oauth/authorize", params=params).headers["content-security-policy"]
    assert policy.endswith("form-action 'self' http://127.0.0.1:3118")

    # Every other page keeps forms to this site alone.
    assert person.get("/account").headers["content-security-policy"].endswith("form-action 'self'")


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai;script-src*/cb",
        "https://user@claude.ai/cb",
        "https://claude.ai:notaport/cb",
        "https://exa mple.com/cb",
        "https://*.example.com/cb",
    ],
)
def test_a_redirect_address_must_name_a_plain_host(client, uri):
    body = {"client_name": "x", "redirect_uris": [uri], "token_endpoint_auth_method": "none"}
    resp = client.post("/oauth/register", json=body)
    assert resp.status_code == 400 and resp.json()["error"] == "invalid_redirect_uri"


# --- Changes the person allowed --------------------------------------------------------

WRITES = "read write offline_access"


def _connect(client, person, *, tick: bool, scope: str = WRITES) -> dict:
    """Approve Claude (asking for `scope`), ticking the box for changes or not, and
    return its tokens."""
    app = _register(client)
    params = _authorize_params(app["client_id"], scope=scope)
    page = person.get("/oauth/authorize", params=params, follow_redirects=False)
    assert page.status_code == 200, page.text
    form = {k: v for k, v in params.items() if k not in ("response_type", "code_challenge_method")}
    form["decision"] = "allow"
    if tick:
        form["changes"] = "allow"
    resp = person.post_form("/oauth/authorize", form)
    code = parse_qs(urlsplit(resp.headers["location"]).query)["code"][0]
    tokens = _tokens(client, app["client_id"], code)
    assert tokens.status_code == 200, tokens.text
    return tokens.json() | {"_page": page.text, "_client_id": app["client_id"]}


def _mcp(client, token: str, method: str, params: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    resp = client.post("/mcp", json=body, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _tool_names(client, token: str) -> set[str]:
    return {t["name"] for t in _mcp(client, token, "tools/list")["result"]["tools"]}


def _next_week() -> str:
    from app.services import polls

    return (polls.local_now() + timedelta(days=7)).date().isoformat()


def _start_poll(client, token: str, **arguments):
    arguments = {
        "question": "Should we add a dog run?",
        "options": ["Yes", "No"],
        "closes_on": _next_week(),
        **arguments,
    }
    return _mcp(client, token, "tools/call", {"name": "create_poll", "arguments": arguments})


def test_the_board_can_let_an_app_start_polls_with_a_separate_tick(client, client_for, db):
    board = client_for(Role.BOARD, "chair@example.com")
    tokens = _connect(client, board, tick=True)
    page = tokens["_page"]
    assert "Also let Claude write polls as drafts only the board sees" in page
    assert "publish a poll, which emails every owner a link to vote" in page
    assert tokens["scope"] == "read write"
    listed = _mcp(client, tokens["access_token"], "tools/list")["result"]["tools"]
    tools = {t["name"]: t for t in listed}
    changes = {"create_poll", "update_poll", "publish_poll"}
    hints = {n: tools[n]["annotations"] for n in changes}
    assert not any(h["readOnlyHint"] for h in hints.values())
    assert hints["publish_poll"]["openWorldHint"] is True  # it emails every owner
    assert hints["create_poll"]["openWorldHint"] is False  # a draft reaches no one
    assert hints["update_poll"]["destructiveHint"] is True  # it replaces what was there
    assert tools["create_poll"]["inputSchema"]["required"] == ["question", "options", "closes_on"]
    writes = changes | {"mark_duty_done", "close_action_item"}  # the board keeps duties too
    writes |= {
        "decide_finding",
        "update_report_draft",
        "revise_report",
        "publish_report",
        "set_report_visibility",
        "share_report",
    }  # and works through and publishes the reports kept for it
    writes |= {"check_mail_now", "run_automation_now", "accept_held_mail"}  # and the inbox
    writes |= {"change_automation", "set_automation_status"}  # and changes automations
    writes |= {"draft_reading_guide", "edit_reading_guide", "confirm_reading_guide"}  # budgets
    assert "run a scheduled automation now" in page
    assert "mark duties and action items done" in page
    assert all(t["annotations"]["readOnlyHint"] for n, t in tools.items() if n not in writes)
    assert not any(tools[n]["annotations"]["readOnlyHint"] for n in writes)
    assert "preview_weekly_review" not in tools  # admins only
    approved = db.scalar(select(AuditLog).where(AuditLog.action == "oauth.approved"))
    assert approved.details["scope"] == "read write"


def test_without_the_tick_the_app_only_reads(client, client_for):
    board = client_for(Role.BOARD, "chair@example.com")
    tokens = _connect(client, board, tick=False)
    assert tokens["scope"] == "read"
    assert "create_poll" not in _tool_names(client, tokens["access_token"])
    answer = _start_poll(client, tokens["access_token"])
    assert answer["error"]["message"] == "There's no tool called create_poll."


def test_someone_who_cant_start_polls_is_never_offered_it(client, client_for):
    owner = client_for(Role.HOMEOWNER)
    tokens = _connect(client, owner, tick=True)  # even a forged tick does nothing
    assert "Also let Claude" not in tokens["_page"]
    assert "can't change anything" in tokens["_page"]
    assert tokens["scope"] == "read"
    assert "create_poll" not in _tool_names(client, tokens["access_token"])


def test_an_app_that_only_asked_to_read_is_not_offered_changes(client, client_for):
    board = client_for(Role.BOARD, "chair@example.com")
    tokens = _connect(client, board, tick=True, scope="read offline_access")
    assert "Also let Claude" not in tokens["_page"]
    assert tokens["scope"] == "read"


def test_approving_again_without_the_tick_takes_changes_away_at_once(client, client_for, db):
    board = client_for(Role.BOARD, "chair@example.com")
    first = _connect(client, board, tick=True)
    params = _authorize_params(first["_client_id"], scope=WRITES)
    form = {k: v for k, v in params.items() if k not in ("response_type", "code_challenge_method")}
    board.post_form("/oauth/authorize", {**form, "decision": "allow"})
    assert db.scalar(select(OAuthGrant)).scope == "read"
    # The token it already holds loses the change too.
    assert "create_poll" not in _tool_names(client, first["access_token"])


def test_a_personal_access_token_only_reads(client, db, make_user):
    from app.usecases import access_tokens
    from app.usecases.base import Actor

    board = make_user(Role.BOARD, "chair@example.com")
    pat = access_tokens.create(db, Actor(board), name="script", days=30).secret
    assert "create_poll" not in _tool_names(client, pat)


def _call_tool(client, token: str, name: str, **arguments) -> dict:
    answer = _mcp(client, token, "tools/call", {"name": name, "arguments": arguments})["result"]
    assert "isError" not in answer, answer
    return answer["structuredContent"]


def test_an_app_drafts_changes_and_publishes_a_poll_as_the_website_does(
    client, client_for, db, outbox
):
    from app.models import EmailMessage, Poll

    client_for(Role.HOMEOWNER, "owner@example.com")
    board = client_for(Role.BOARD, "chair@example.com")
    token = _connect(client, board, tick=True)["access_token"]
    answer = _start_poll(
        client, token, background="By the tennis courts.", options=["Yes", " No ", ""]
    )["result"]
    assert "isError" not in answer, answer
    data = answer["structuredContent"]
    assert data["message"].startswith("Saved as a draft.")
    poll = db.scalar(select(Poll))
    assert data["poll"]["summary"]["is_draft"] is True and poll.published_at is None
    assert [c["label"] for c in data["poll"]["choices"]] == ["Yes", "No"]
    assert db.scalar(select(EmailMessage)) is None and not outbox

    data = _call_tool(client, token, "update_poll", poll_id=poll.id, closes_time="20:00",
                      options=["Yes", "No", "Only small dogs"])  # fmt: skip
    assert data["message"] == "Saved your changes to the draft."
    assert data["poll"]["background"] == "By the tennis courts."  # left as it was
    assert len(data["poll"]["choices"]) == 3

    data = _call_tool(client, token, "publish_poll", poll_id=poll.id)
    assert data["message"].startswith("Your poll is open until ")
    assert data["message"].endswith("at 8:00 PM. Emailed 2 people.")
    assert data["poll"]["summary"]["is_open"] is True and data["poll"]["results"] == []
    emails = db.scalars(select(EmailMessage).where(EmailMessage.kind == "poll"))
    queued = sorted(m.to_email for m in emails)
    assert queued == ["chair@example.com", "owner@example.com"]
    assert sorted(m.to for m in outbox if "dog run" in m.subject) == queued  # sent after
    opened = db.scalar(select(AuditLog).where(AuditLog.action == "poll.opened"))
    assert opened.actor_id == board.user.id

    later = (date.today() + timedelta(days=40)).isoformat()
    data = _call_tool(client, token, "update_poll", poll_id=poll.id, closes_on=later)
    assert data["message"].startswith("The poll now closes ")
    refused = _mcp(client, token, "tools/call", {"name": "update_poll",
                   "arguments": {"poll_id": poll.id, "question": "Cats?"}})["result"]  # fmt: skip
    assert refused["isError"] is True and "only its closing time" in refused["content"][0]["text"]


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"options": ["Yes"]}, "at least two answers"),
        ({"options": ["Yes", "yes"]}, "listed twice"),
        ({"closes_on": "2020-01-01"}, "in the future"),
        ({"closes_on": "next Friday"}, "the day the poll closes"),
        ({"closes_time": "8pm"}, "closing time"),
        ({"options": "Yes, No"}, "options must be a list"),
    ],
)
def test_a_poll_the_website_would_refuse_comes_back_as_a_tool_error(
    client, client_for, db, arguments, message
):
    from app.models import Poll

    board = client_for(Role.BOARD, "chair@example.com")
    tokens = _connect(client, board, tick=True)
    answer = _start_poll(client, tokens["access_token"], **arguments)["result"]
    assert answer["isError"] is True
    assert message in answer["content"][0]["text"]
    assert db.scalar(select(Poll)) is None


def test_a_board_member_who_loses_the_role_loses_the_tool(client, client_for, db):
    board = client_for(Role.BOARD, "chair@example.com")
    tokens = _connect(client, board, tick=True)
    board.user.role = Role.HOMEOWNER.value
    db.commit()
    assert "create_poll" not in _tool_names(client, tokens["access_token"])
    assert "error" in _start_poll(client, tokens["access_token"])
