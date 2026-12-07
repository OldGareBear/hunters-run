"""The MCP endpoint: a program signs in with a personal access token, then lists and
calls read tools that show only what the person could see on the website."""

from __future__ import annotations

from datetime import date

import pytest

from app.config import get_settings
from app.models import Duty
from app.permissions import Role
from app.services import documents as doc_service
from app.usecases import access_tokens
from app.usecases.base import Actor

LATEST = "2025-06-18"


@pytest.fixture
def token_for(db, make_user):
    def _for(role: Role, email: str | None = None) -> str:
        user = make_user(role, email)
        return access_tokens.create(db, Actor(user), name="Claude", days=30).secret

    return _for


@pytest.fixture
def call(client):
    counter = iter(range(1, 1000))

    def _call(token: str, method: str, params: dict | None = None, **headers):
        message = {"jsonrpc": "2.0", "id": next(counter), "method": method}
        if params is not None:
            message["params"] = params
        return client.post(
            "/mcp",
            json=message,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
        )

    return _call


def _tool(call, token, name, **arguments):
    resp = call(token, "tools/call", {"name": name, "arguments": arguments})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture
def library(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    for title, text, roles in [
        (
            "Pool rules",
            "The pool opens at 10 AM. Guests swim with an owner.",
            ["homeowner", "board"],
        ),
        ("Executive session", "The pool contractor dispute was discussed.", ["board"]),
    ]:
        doc_service.create_document(
            db,
            uploader=admin,
            title=title,
            description="",
            filename=f"{title}.txt",
            data=text.encode(),
            declared_type="text/plain",
            roles=roles,
        )
    db.commit()


def test_a_program_needs_a_working_token(client, token_for):
    resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == (
        'Bearer resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp",'
        ' scope="read write"'
    )
    resp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Authorization": "Bearer hoa_pat_not-a-real-one"},
    )
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"].endswith(', error="invalid_token"')
    assert resp.json() == {"error": "That access token doesn't work here."}


def test_initialize_then_list_tools(call, token_for):
    token = token_for(Role.HOMEOWNER)
    resp = call(token, "initialize", {"protocolVersion": LATEST, "capabilities": {},
                                      "clientInfo": {"name": "test", "version": "1"}})  # fmt: skip
    result = resp.json()["result"]
    assert result["protocolVersion"] == LATEST
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert result["serverInfo"]["title"] == f"{get_settings().hoa_name} portal"
    assert "read-only" in result["instructions"]

    tools = call(token, "tools/list").json()["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"search_documents", "upcoming_events", "my_reservations"} <= names
    assert "upcoming_duties" not in names  # the board's and management's list
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    assert all(t["inputSchema"]["type"] == "object" for t in tools)


def test_an_unknown_version_gets_the_newest(call, token_for):
    resp = call(token_for(Role.HOMEOWNER), "initialize", {"protocolVersion": "1999-01-01"})
    assert resp.json()["result"]["protocolVersion"] == "2025-11-25"


def test_notifications_get_no_body(client, token_for):
    token = token_for(Role.HOMEOWNER)
    resp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 202 and resp.content == b""


def test_search_shows_only_what_the_person_may_read(call, token_for, library, monkeypatch):
    monkeypatch.setattr(get_settings(), "retrieval", "keyword")
    owner = token_for(Role.HOMEOWNER, "owner@example.com")
    board = token_for(Role.BOARD, "board@example.com")

    result = _tool(call, owner, "search_documents", query="pool")["result"]
    titles = {p["title"] for p in result["structuredContent"]["passages"]}
    assert titles == {"Pool rules"}
    assert "Pool rules" in result["content"][0]["text"]

    result = _tool(call, board, "search_documents", query="pool")["result"]
    assert "Executive session" in {p["title"] for p in result["structuredContent"]["passages"]}

    docs = _tool(call, owner, "list_documents")["result"]["structuredContent"]["documents"]
    assert [d["title"] for d in docs] == ["Pool rules"]
    hidden = _tool(call, board, "list_documents")["result"]["structuredContent"]["documents"]
    secret_id = next(d["id"] for d in hidden if d["title"] == "Executive session")
    result = _tool(call, owner, "get_document", document_id=secret_id)["result"]
    assert result["isError"] and result["structuredContent"]["error"]["code"] == "not_found"


def test_duties_are_offered_and_answered_only_for_the_board(call, db, token_for):
    db.add(Duty(title="File the annual report", owners=["board"], first_due=date(2099, 1, 1),
                repeat="none"))  # fmt: skip
    db.commit()
    owner = token_for(Role.HOMEOWNER, "owner@example.com")
    board = token_for(Role.BOARD, "board@example.com")
    resp = call(owner, "tools/call", {"name": "upcoming_duties", "arguments": {}}).json()
    assert resp["error"]["code"] == -32602
    names = {t["name"] for t in call(board, "tools/list").json()["result"]["tools"]}
    assert "upcoming_duties" in names
    result = _tool(call, board, "upcoming_duties", days=366)["result"]
    assert not result.get("isError")
    assert result["structuredContent"] == {"duties": []}  # 2099 is beyond a year away


def test_dates_come_back_as_iso_strings(call, token_for):
    token = token_for(Role.HOMEOWNER)
    result = _tool(call, token, "amenity_open_times", space="tennis", date="2099-03-02")
    times = result["result"]["structuredContent"]
    assert times["day"] == "2099-03-02" and times["space"]["slug"] == "tennis"
    result = _tool(call, token, "amenity_open_times", space="moon", date="2099-03-02")
    assert result["result"]["structuredContent"]["error"]["code"] == "not_found"
    result = _tool(call, token, "amenity_open_times", space="tennis", date="next week")
    assert result["result"]["isError"] and "2027-03-01" in result["result"]["content"][0]["text"]


def test_bad_calls_are_json_rpc_errors(call, client, token_for):
    token = token_for(Role.HOMEOWNER)
    assert call(token, "resources/list").json()["error"]["code"] == -32601
    resp = call(token, "tools/call", {"name": "list_documents", "arguments": {"x": 1}})
    assert resp.json()["error"]["code"] == -32602
    assert call(token, "tools/call", {"name": "nope"}).json()["error"]["code"] == -32602
    resp = client.post(
        "/mcp",
        content=b"{not json",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    assert resp.status_code == 400 and resp.json()["error"]["code"] == -32700
    resp = client.post(
        "/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        headers={"Authorization": f"Bearer {token}"},
    )  # fmt: skip
    assert resp.status_code == 400 and resp.json()["error"]["code"] == -32600


def test_transport_rules(call, client, token_for):
    token = token_for(Role.HOMEOWNER)
    assert client.get("/mcp").status_code == 405
    assert client.get("/mcp").headers["allow"] == "POST"
    assert call(token, "ping", **{"Origin": "https://evil.example"}).status_code == 403
    assert call(token, "ping", **{"Origin": "http://testserver"}).json()["result"] == {}
    assert call(token, "ping", **{"MCP-Protocol-Version": "1999-01-01"}).status_code == 400
    assert call(token, "ping", **{"MCP-Protocol-Version": LATEST}).status_code == 200
