"""Communities: their own settings, and which one a web address belongs to.

A community inherits every setting from the deployment (environment and secret) and
overrides only what it sets in communities.settings, a whitelist (COMMUNITY_FIELDS). Its
name, if set, is its HOA_NAME, and its BASE_URL is its web address: a request whose host
matches it is for that community. Any other host is for the first community, so the
deployment's own address keeps working.

Both are read from the database at most once a minute per process; changes made here
clear this process's copy straight away.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from threading import Lock
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select

from app.config import COMMUNITY_FIELDS, Settings, base_settings, with_overrides
from app.tenancy import DEFAULT_COMMUNITY_ID

TTL_SECONDS = 60


@dataclass
class _Row:
    id: int
    slug: str
    name: str
    overrides: dict[str, Any]


_lock = Lock()
_cache: dict[str, Any] = {}


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _rows() -> dict[int, _Row]:
    with _lock:
        hit = _cache.get("rows")
        if hit and hit[0] > time.monotonic():
            return hit[1]
    from app.db import get_engine
    from app.models import Community

    with get_engine().connect() as conn:  # communities has no row-level security
        t = Community.__table__
        rows = {
            r.id: _Row(r.id, r.slug, r.name or "", dict(r.settings or {}))
            for r in conn.execute(select(t.c.id, t.c.slug, t.c.name, t.c.settings))
        }
    with _lock:
        _cache["rows"] = (time.monotonic() + TTL_SECONDS, rows)
        _cache.pop("settings", None)
    return rows


def _overrides(row: _Row) -> dict[str, Any]:
    over = {k: v for k, v in row.overrides.items() if k in COMMUNITY_FIELDS}
    if row.name:
        over.setdefault("hoa_name", row.name)
    return over


def settings_for(community_id: int) -> Settings:
    rows = _rows()
    with _lock:
        cached = _cache.setdefault("settings", {})
        if community_id in cached:
            return cached[community_id]
    row = rows.get(community_id)
    settings = with_overrides(base_settings(), _overrides(row)) if row else base_settings()
    with _lock:
        _cache.setdefault("settings", {})[community_id] = settings
    return settings


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def community_for_host(host: str) -> int:
    host = host.split(":")[0].strip().lower()
    if host:
        for cid in sorted(_rows()):
            if cid != DEFAULT_COMMUNITY_ID and _host(settings_for(cid).base_url) == host:
                return cid
    return DEFAULT_COMMUNITY_ID


def community_for_scope(scope) -> int:
    for name, value in scope.get("headers") or ():
        if name == b"host":
            return community_for_host(value.decode("latin-1"))
    return DEFAULT_COMMUNITY_ID


# --- Changes (the CLI) ---------------------------------------------------------------


def parse_setting(item: str) -> tuple[str, str]:
    key, sep, value = item.partition("=")
    key = key.strip().lower()
    if not sep or key not in COMMUNITY_FIELDS:
        raise ValueError(
            f"{item!r}: use KEY=VALUE with one of {', '.join(sorted(COMMUNITY_FIELDS))}"
        )
    return key, value


def check(db, community, overrides: dict[str, Any]) -> Settings:
    """The community's settings with these values, or ValueError. Changes nothing."""
    from app.models import Community

    row = _Row(community.id, community.slug, community.name, overrides)
    settings = with_overrides(base_settings(), _overrides(row))  # validates the values
    host = _host(settings.base_url)
    if community.id != DEFAULT_COMMUNITY_ID and host == _host(base_settings().base_url):
        raise ValueError("BASE_URL must differ from the deployment's own address")
    for other in db.scalars(select(Community).where(Community.id != community.id)):
        theirs = with_overrides(
            base_settings(), _overrides(_Row(0, "", other.name, other.settings))
        )
        if other.id != DEFAULT_COMMUNITY_ID and _host(theirs.base_url) == host:
            raise ValueError(f"community {other.slug!r} already uses {host}")
    return settings
