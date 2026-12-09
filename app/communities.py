"""Communities: their own settings, and which one a web address belongs to.

A community inherits settings from the deployment (environment and secret) and overrides
only what it sets in communities.settings, a whitelist (COMMUNITY_FIELDS), and its own
passwords, sealed in communities.secrets (COMMUNITY_SECRETS). Any community but the first
never inherits who it is, its address, its contacts or its mail credentials
(NOT_INHERITED): an unset one is off, never the first community's. Its name, if set, is
its HOA_NAME, and its BASE_URL is its web address. That is either a name of its own
(https://NAME.WEB_DOMAIN, or any host), so a request whose host matches it is for that
community, or one path on WEB_DOMAIN itself (https://WEB_DOMAIN/NAME), so a request to
that path or under it is (app/main.py serves it there). A host under the deployment's
WEB_DOMAIN that matches no community is found nowhere (None). Any other host is for the
first community, so the deployment's own address keeps working.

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

from app.config import (
    COMMUNITY_FIELDS,
    COMMUNITY_SECRETS,
    Settings,
    base_settings,
    with_overrides,
)
from app.tenancy import DEFAULT_COMMUNITY_ID

TTL_SECONDS = 60


@dataclass
class _Row:
    id: int
    slug: str
    name: str
    overrides: dict[str, Any]
    secrets: str = ""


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
            r.id: _Row(r.id, r.slug, r.name or "", dict(r.settings or {}), r.secrets or "")
            for r in conn.execute(select(t.c.id, t.c.slug, t.c.name, t.c.settings, t.c.secrets))
        }
    with _lock:
        _cache["rows"] = (time.monotonic() + TTL_SECONDS, rows)
        _cache.pop("settings", None)
    return rows


def secrets_context(community_id: int) -> str:
    return f"community:{community_id}"


def _overrides(row: _Row) -> dict[str, Any]:
    over = {k: v for k, v in row.overrides.items() if k in COMMUNITY_FIELDS}
    if row.name:
        over.setdefault("hoa_name", row.name)
    if row.secrets:
        from app.security.secretbox import unseal

        sealed = unseal(row.secrets, secrets_context(row.id))
        over.update({k: v for k, v in sealed.items() if k in COMMUNITY_SECRETS})
    return over


def _settings(row: _Row) -> Settings:
    return with_overrides(
        base_settings(), _overrides(row), inherit_all=row.id == DEFAULT_COMMUNITY_ID
    )


def settings_for(community_id: int) -> Settings:
    rows = _rows()
    with _lock:
        cached = _cache.setdefault("settings", {})
        if community_id in cached:
            return cached[community_id]
    row = rows.get(community_id)
    settings = _settings(row) if row else base_settings()
    with _lock:
        _cache.setdefault("settings", {})[community_id] = settings
    return settings


def slug_of(community_id: int) -> str:
    """A community's slug, its name in addresses ("" if there's no such community)."""
    row = _rows().get(community_id)
    return row.slug if row else ""


def community_by_slug(slug: str) -> int | None:
    """The community with this slug, matched without regard to case."""
    slug = slug.strip().lower()
    for cid, row in sorted(_rows().items()):
        if slug and row.slug.lower() == slug:
            return cid
    return None


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _address(url: str) -> tuple[str, str]:
    """A web address as (host, path): the path is "" for a whole host, else like "/birch"."""
    parsed = urlparse(url)
    return (parsed.hostname or "").lower(), parsed.path.rstrip("/").lower()


def _where(address: tuple[str, str]) -> str:
    return address[0] + address[1]


def _under_web_domain(host: str) -> bool:
    domain = base_settings().web_domain.strip().strip(".").lower()
    return bool(domain) and (host == domain or host.endswith("." + domain))


def community_for_host(host: str) -> int | None:
    """The community this host is its address of. None: under WEB_DOMAIN but no one's."""
    host = host.split(":")[0].strip().lower()
    if host:
        for cid in sorted(_rows()):
            if _address(settings_for(cid).base_url) == (host, ""):
                return cid
        if _under_web_domain(host):
            return None
    return DEFAULT_COMMUNITY_ID


def community_at(host: str, path: str) -> tuple[int, str] | None:
    """The community whose address is this path on this host (or a path above it), and
    that path as the community's address spells it, like "/birch". None: no one's."""
    host = host.split(":")[0].strip().lower()
    path = path.lower()
    found = None
    for cid in sorted(_rows()):
        theirs, prefix = _address(settings_for(cid).base_url)
        if theirs == host and prefix and (path == prefix or path.startswith(prefix + "/")):
            if found is None or len(prefix) > len(found[1]):
                found = (cid, prefix)
    return found


def community_for_scope(scope) -> int | None:
    for name, value in scope.get("headers") or ():
        if name == b"host":
            return community_for_host(value.decode("latin-1"))
    return DEFAULT_COMMUNITY_ID


# --- Changes (the CLI) ---------------------------------------------------------------


def can_keep_secrets() -> bool:
    """Whether this deployment can seal a community's own secrets (it needs
    SECRETS_ENCRYPTION_KEY)."""
    from app.security.secretbox import available

    return available()


def set_secret(db, community_id: int, name: str, value: str) -> None:
    """Save one of a community's own secrets, or clear it with an empty value. The
    caller commits; this process's copy of the settings is cleared straight away."""
    from app.models import Community
    from app.security.secretbox import seal, unseal

    if name not in COMMUNITY_SECRETS:
        raise ValueError(f"{name!r} isn't a community secret")
    row = db.get(Community, community_id)
    if row is None:
        raise ValueError(f"no community {community_id}")
    ctx = secrets_context(community_id)
    values = unseal(row.secrets, ctx)
    if value:
        values[name] = value
    else:
        values.pop(name, None)
    row.secrets = seal(values, ctx) if values else ""
    db.flush()
    clear_cache()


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

    row = _Row(community.id or 0, community.slug, community.name, overrides, community.secrets)
    settings = _settings(row)  # validates the values
    host, path = address = _address(settings.base_url)
    if community.id != DEFAULT_COMMUNITY_ID:
        if not overrides.get("base_url"):
            raise ValueError("BASE_URL is required: the community's own web address")
        if address == (_host(base_settings().base_url), ""):
            raise ValueError("BASE_URL must differ from the deployment's own address")
    domain = base_settings().web_domain.strip().strip(".").lower()
    if overrides.get("base_url") and (path or _under_web_domain(host)):
        # The certificate covers the domain and one name under it, and only https is
        # served. A path is served on the domain itself, one name deep.
        name = host[: -len(domain) - 1] if host != domain else ""
        https = settings.base_url.lower().startswith("https://")
        as_name = bool(name) and "." not in name and not path
        as_path = host == domain and _path_name_ok(path[1:])
        if not domain or not https or not (as_name or as_path):
            raise ValueError(
                f"BASE_URL must look like https://NAME.{domain or 'WEB_DOMAIN'} or "
                f"https://{domain or 'WEB_DOMAIN'}/NAME, one name deep"
            )
    for other in db.scalars(select(Community).where(Community.id != community.id)):
        theirs = _settings(_Row(other.id, other.slug, other.name, dict(other.settings or {})))
        if _address(theirs.base_url) == address:
            raise ValueError(f"community {other.slug!r} already uses {_where(address)}")
    return settings


def _path_name_ok(name: str) -> bool:
    """A name the domain can give a community as a path: not one of its own pages."""
    from app.platform import RESERVED, SLUG_RE

    return bool(SLUG_RE.fullmatch(name)) and "--" not in name and name not in RESERVED
