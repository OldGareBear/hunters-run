"""AWS Lambda entry point.

The same container image backs two functions (see infra/app):

- web: API Gateway sends HTTP requests here; Mangum runs them through the FastAPI app.
- tasks: background work, started by the hourly schedule, by the web function
  (email right after an action, "Check Dropbox now") or by the deploy workflow
  (database migrations). Its events look like {"task": "worker"}. SES also starts it
  with mail for the boards' own addresses (app/services/inbound_email.receive).

A schedule also sends the web function {"task": "ping"} every five minutes, so a copy
of it stays loaded and a visitor rarely waits for one to start. The ping touches
nothing: not the database, which would then never get to sleep.

Only AWS principals with lambda:InvokeFunction can send a task event; an HTTP
request through API Gateway always arrives in the API Gateway event format.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger("app.lambda")
logging.getLogger().setLevel(logging.INFO)

_http_handler = None


def _load_web() -> Any:
    global _http_handler
    if _http_handler is None:
        from mangum import Mangum

        from app.main import app

        _http_handler = Mangum(app, lifespan="off")
    return _http_handler


def _web(event: dict, context: Any) -> dict:
    return _load_web()(event, context)


def _start_up() -> None:
    """Load what every request needs while Lambda starts this copy, not on its first
    request: the app and its modules, the settings (which reads the AWS secret), the
    database engine and the page layout. Nothing here connects to the database."""
    try:
        _load_web()
        from app.db import get_engine
        from app.web import templates

        get_engine()  # connects only when first used
        for name in ("base.html", "auth/login.html", "error.html"):
            templates.env.get_template(name)
    except Exception:  # the first request tries again and reports the problem
        log.exception("start-up loading failed")


if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    _start_up()


def _migrate() -> str:
    from alembic import command
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, pool

    from app.config import get_settings

    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))

    # After a rollback, the database can be at a revision this (older) code doesn't have.
    # Migrations must work with the previous release (DEPLOY.md), so leave the schema be;
    # upgrading would fail and stop the deploy of the rollback.
    known = {r.revision for r in ScriptDirectory.from_config(cfg).walk_revisions()}
    engine = create_engine(get_settings().database_url, poolclass=pool.NullPool)
    try:
        with engine.connect() as conn:
            current = MigrationContext.configure(conn).get_current_heads()
    finally:
        engine.dispose()
    newer = sorted(r for r in current if r not in known)
    if newer:
        msg = f"database is at {', '.join(newer)}, newer than this code; schema left as it is"
        log.warning(msg)
        return msg
    command.upgrade(cfg, "head")
    return "migrated"


def _outbox() -> str:
    from app.db import session_factory
    from app.email.outbox import deliver_pending

    db = session_factory()()
    try:
        return f"sent {deliver_pending(db)}"
    finally:
        db.close()


def _dropbox_sync(actor_id: int | None = None) -> str:
    from app.routes.documents import _run_sync

    _run_sync(actor_id)
    return "synced"


def _embed() -> str:
    """Embed every passage still waiting (after adding VOYAGE_API_KEY), for up to 10
    minutes of the function's 15; run it again if it says some are left."""
    from app.db import session_factory
    from app.rag.embed_pass import embed_waiting

    db = session_factory()()
    try:
        return embed_waiting(db, seconds=10 * 60).summary()
    finally:
        db.close()


def _worker() -> str:
    from app.worker import run_once

    return f"sent {run_once(force_sync=True)}"


def run_task(event: dict) -> dict:
    from app.tenancy import DEFAULT_COMMUNITY_ID, for_community

    task = event.get("task")
    if task == "ping":  # keeps this copy loaded; see the module's docstring
        return {"task": task, "result": "warm"}
    if task == "migrate":
        return _log(task, _migrate())
    if task == "worker":  # the schedule's pass covers every community
        return _log(task, _worker())
    with for_community(int(event.get("community_id") or DEFAULT_COMMUNITY_ID)):
        return _log(task, _community_task(task, event))


def _log(task: str, result: str) -> dict:
    log.info("task %s: %s", task, result)
    return {"task": task, "result": result}


def _head_start(head_start_id: int) -> str:
    from app.db import session_factory
    from app.services.helpers import runs

    db = session_factory()()
    try:
        done = runs.run(db, head_start_id)
        return done.status if done else "already taken"
    finally:
        db.close()


def _finance_report(report_id: int) -> str:
    from app.db import session_factory
    from app.services.finances import reports

    db = session_factory()()
    try:
        return reports.run_task(db, report_id)
    finally:
        db.close()


def _catch_up(automation_id: int | None) -> str:
    from app.db import session_factory
    from app.worker import catch_up

    db = session_factory()()
    try:
        return catch_up(db, automation_id)
    finally:
        db.close()


def _community_task(task: str | None, event: dict) -> str:
    if task == "outbox":
        result = _outbox()
    elif task == "head-start":
        result = _head_start(int(event["head_start_id"]))
    elif task == "finance-report":
        result = _finance_report(int(event["report_id"]))
    elif task == "embed":
        result = _embed()
    elif task == "reading-guide":
        from app.usecases.reading_guides import _draft_now

        _draft_now(int(event["guide_id"]))
        result = "drafted"
    elif task == "catch-up":
        aid = event.get("automation_id")
        result = _catch_up(int(aid) if aid else None)
    elif task == "dropbox-sync":
        actor = event.get("actor_id")
        result = _dropbox_sync(int(actor) if actor else None)
    else:
        raise ValueError(f"unknown task {task!r}")
    return result


def _board_mail(event: dict) -> dict:
    """Mail SES received for the boards' own addresses (DEPLOY.md, step 19)."""
    from app.services.inbound_email import receive

    outcomes = receive(event)
    return {"task": "board-mail", "result": ", ".join(outcomes) or "nothing"}


def handler(event: Any, context: Any) -> Any:
    from app.services.inbound_email import is_ses_event

    if isinstance(event, dict) and "task" in event:
        return run_task(event)
    if is_ses_event(event):
        return _board_mail(event)
    return _web(event, context)
