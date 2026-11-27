"""Wake the database a moment before a visitor needs it.

Neon puts the database to sleep after a few idle minutes, and the first query after that
waits for it to start. A page that doesn't read the database itself (the platform's own
landing page) can call POST /wake from its script once it has loaded: by the time the
visitor signs up or signs in, the database is up. Scripts, not the page request, so
link previews and most crawlers, which don't run scripts, don't wake it.

At most one wake per copy of the app every few minutes: a page left open, or someone
calling it in a loop, can't keep the database up for longer than real visits would. API
Gateway's own rate limit (infra/app) caps the calls themselves.
"""

from __future__ import annotations

import logging
import time
from threading import Lock

from sqlalchemy import text

log = logging.getLogger(__name__)

PATH = "/wake"
GAP_SECONDS = 4 * 60  # Neon keeps a woken database up about 5 minutes

_lock = Lock()
_last: float | None = None


def wake() -> bool:
    """Run a trivial query, unless one ran in the last GAP_SECONDS. True if it ran."""
    global _last
    now = time.monotonic()
    with _lock:
        if _last is not None and now - _last < GAP_SECONDS:
            return False
        _last = now
    from app.db import get_engine

    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # a failed wake changes nothing for the visitor
        log.warning("database wake failed: %s", type(exc).__name__)
    return True


def reset() -> None:
    """For tests."""
    global _last
    with _lock:
        _last = None
