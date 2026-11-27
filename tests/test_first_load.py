"""What keeps a visitor from waiting on a copy of the web function to start: the
5-minute ping, the start-up loading, icons and static files that don't read the
database, and browsers keeping fingerprinted files."""

from __future__ import annotations

import subprocess  # noqa: S404 - runs this repo's own Python, nothing from outside
import sys
from pathlib import Path

import pytest

from app import main as app_main

ROOT = Path(__file__).parents[1]


def test_the_ping_touches_nothing(monkeypatch):
    from app import lambda_handler

    def boom(*a, **kw):
        pytest.fail("the ping loaded the app or touched the database")

    monkeypatch.setattr(lambda_handler, "_load_web", boom)
    monkeypatch.setattr("app.db.get_engine", boom)
    monkeypatch.setattr("app.db.session_factory", boom)
    assert lambda_handler.handler({"task": "ping"}, None) == {"task": "ping", "result": "warm"}


def test_the_schedule_pings_the_web_function_every_five_minutes():
    tf = (ROOT / "infra/app/main.tf").read_text()

    def block(kind: str) -> str:
        return tf.split(f'resource "{kind}" "keep_warm"', 1)[1].split("\n}\n", 1)[0]

    assert 'schedule_expression = "rate(5 minutes)"' in block("aws_cloudwatch_event_rule")
    target = block("aws_cloudwatch_event_target")
    assert "aws_lambda_function.web.arn" in target and 'task = "ping"' in target
    allow = block("aws_lambda_permission")
    assert "aws_lambda_function.web.function_name" in allow
    assert "aws_cloudwatch_event_rule.keep_warm.arn" in allow


def test_start_up_loads_the_app_without_connecting(monkeypatch):
    from app import lambda_handler

    monkeypatch.setattr(lambda_handler, "_http_handler", None)
    connects = []
    monkeypatch.setattr("app.db.Engine.connect", lambda self: connects.append(1), raising=False)
    lambda_handler._start_up()
    assert lambda_handler._http_handler is not None and connects == []


def _fresh_python(code: str) -> str:
    """Run `code` in a new interpreter, so modules this test run already loaded don't count."""
    out = subprocess.run(  # noqa: S603 - a fixed command, no outside input
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_start_up_runs_only_on_lambda():
    assert _fresh_python("import app.lambda_handler as h; print(h._http_handler is None)") == "True"


def test_the_pdf_libraries_load_only_when_a_pdf_is_made():
    code = "import sys, app.main; print(sorted({'fpdf', 'pypdf', 'numpy'} & set(sys.modules)))"
    assert _fresh_python(code) == "[]"


@pytest.mark.parametrize(
    "path",
    [
        "/favicon.ico",
        "/apple-touch-icon.png",
        "/apple-touch-icon-precomposed.png",
        "/apple-touch-icon-120x120-precomposed.png",
    ],
)
def test_icons_are_answered_without_the_database(monkeypatch, client, path):
    monkeypatch.setattr(app_main, "community_for", lambda scope: pytest.fail("looked up"))
    resp = client.get(path)
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert "max-age=604800" in resp.headers["cache-control"]
    assert client.head(path).content == b""
    assert client.post(path).status_code == 405


def test_static_files_skip_the_community_lookup_and_are_kept(monkeypatch, client):
    from app.web import asset

    page = client.get("/login").text
    assert 'rel="icon" type="image/png" href="data:image/png;base64,' in page
    assert 'rel="apple-touch-icon" href="/apple-touch-icon.png"' in page

    monkeypatch.setattr(app_main, "community_for", lambda scope: pytest.fail("looked up"))
    resp = client.get(asset("app.css"))
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert "max-age=3600" in client.get("/static/app.css").headers["cache-control"]
    assert client.get("/static/nope.css").status_code == 404


def test_an_unknown_address_still_gets_no_community_page(monkeypatch, client):
    monkeypatch.setattr(app_main, "community_for", lambda scope: None)
    assert "No community uses this address" in client.get("/login").text


def test_wake_runs_one_query_every_few_minutes(monkeypatch, client):
    from app import wake

    wake.reset()
    monkeypatch.setattr(app_main, "community_for", lambda scope: pytest.fail("looked up"))
    queries = []
    real = wake.wake

    def counted():
        ran = real()
        queries.append(ran)
        return ran

    monkeypatch.setattr(wake, "wake", counted)
    assert client.post("/wake").status_code == 204
    assert client.post("/wake").status_code == 204
    assert queries == [True, False]  # the second came too soon
    assert client.get("/wake").status_code == 405

    now = [1000.0]
    monkeypatch.setattr(wake.time, "monotonic", lambda: now[0])
    wake.reset()
    assert real() is True and real() is False
    now[0] += wake.GAP_SECONDS
    assert real() is True
    wake.reset()


def test_a_failed_wake_is_only_logged(monkeypatch):
    from app import wake

    class Broken:
        def connect(self):
            raise OSError("asleep")

    wake.reset()
    monkeypatch.setattr("app.db.get_engine", lambda: Broken())
    assert wake.wake() is True
    wake.reset()
