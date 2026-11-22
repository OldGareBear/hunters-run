"""Each community's bookable amenities, kept in the amenities table.

Rows are read at most once a minute per process and community; a change made here
clears this process's copy straight away. Every change is checked against all of the
community's amenities together (app.amenities.parse_amenity_data), so a space slug can't
be used twice and a bad rule never reaches the booking code.

Reservations refer to an amenity by its key and space slug, so neither can change once
set. A space can't be removed while it has upcoming bookings; disable the amenity instead.
"""

from __future__ import annotations

import logging
import time
from dataclasses import fields, replace
from threading import Lock

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.amenities import (
    GROUP_KEYS,
    RESERVED_SLUGS,
    SLUG_RE,
    AmenityGroup,
    Rules,
    parse_amenity_data,
    to_config,
)
from app.db import utcnow
from app.models import Amenity, Reservation
from app.tenancy import require_community

log = logging.getLogger(__name__)

TTL_SECONDS = 60
RULE_NAMES = tuple(f.name for f in fields(Rules))
# What an import may set besides the format's own keys.
IMPORT_KEYS = GROUP_KEYS | {"enabled"}

_lock = Lock()
_cache: dict[int, tuple[float, list[AmenityGroup]]] = {}


class AmenityError(ValueError):
    pass


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _config(row: Amenity) -> dict:
    cfg = {
        "label": row.label,
        "spaces": {s["slug"]: s["name"] for s in row.spaces or []},
        **{k: v for k, v in (row.rules or {}).items() if k in RULE_NAMES},
    }
    if row.description:
        cfg["description"] = row.description
    if row.notes:
        cfg["notes"] = list(row.notes)
    return cfg


def _ordered(db: Session) -> list[Amenity]:
    return list(db.scalars(select(Amenity).order_by(Amenity.position, Amenity.id)))


def _groups(rows: list[Amenity]) -> list[AmenityGroup]:
    """Raises AmenityError when the rows together aren't valid."""
    try:
        parsed = parse_amenity_data({r.key: _config(r) for r in rows})
    except ValueError as exc:
        raise AmenityError(str(exc).replace("AMENITIES[", "[")) from exc
    return [replace(g, enabled=r.enabled) for g, r in zip(parsed, rows, strict=True)]


def all_groups() -> list[AmenityGroup]:
    """The current community's amenities, enabled or not, in their order."""
    cid = require_community()
    with _lock:
        hit = _cache.get(cid)
        if hit and hit[0] > time.monotonic():
            return hit[1]
    from app.db import session_factory

    with session_factory()() as db:
        rows = _ordered(db)
        try:
            groups = _groups(rows)
        except AmenityError:  # saved by hand? fall back to the rows that are valid alone
            log.exception("community %s has amenities that don't validate together", cid)
            groups = []
            for r in rows:
                try:
                    groups += _groups([r])
                except AmenityError:
                    continue
    with _lock:
        _cache[cid] = (time.monotonic() + TTL_SECONDS, groups)
    return groups


# --- Changes -------------------------------------------------------------------------


def _check_all(db: Session, changed: Amenity) -> None:
    rows = [r for r in _ordered(db) if r.id != changed.id or changed.id is None]
    if changed not in rows:
        rows.append(changed)
    _groups(rows)


def _parse_spaces(text: str) -> list[dict]:
    """One space per line, as "slug: Name" or just "Name" (the slug is made from it)."""
    spaces = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        slug, sep, name = line.partition(":")
        if not sep:
            name, slug = line, slugify(line)
        spaces.append({"slug": slug.strip().lower(), "name": name.strip()})
    if not spaces:
        raise AmenityError("List at least one space people can book.")
    return spaces


def slugify(text: str) -> str:
    out = "".join(c if c.isalnum() else "-" for c in text.lower())
    return "-".join(p for p in out.split("-") if p)[:59] or "space"


def _booked_slugs(db: Session, key: str) -> set[str]:
    return set(
        db.scalars(
            select(Reservation.space).where(
                Reservation.amenity_group == key,
                Reservation.ends_at > utcnow(),
                Reservation.status.in_(("pending", "confirmed")),
            )
        )
    )


def create(db: Session, *, key: str, label: str) -> Amenity:
    key = key.strip().lower()
    label = label.strip()
    if not SLUG_RE.match(key) or key in RESERVED_SLUGS:
        raise AmenityError("Use lower-case letters, digits and dashes for the short name.")
    if db.scalar(select(Amenity).where(Amenity.key == key)):
        raise AmenityError(f"There's already an amenity called {key!r}.")
    position = max((r.position for r in _ordered(db)), default=-1) + 1
    row = Amenity(
        key=key,
        label=label or key,
        spaces=[{"slug": key, "name": label or key}],
        rules={},
        position=position,
        enabled=False,  # set the rules before people can book it
    )
    _check_all(db, row)
    db.add(row)
    db.flush()
    return row


def _rule_value(name: str, raw: str):
    default = getattr(Rules(), name)
    raw = (raw or "").strip()
    if isinstance(default, bool):
        return raw in ("1", "on", "true", "yes")
    if name in ("open", "close"):
        return raw or default
    if raw == "":
        if name in ("max_upcoming", "max_per_day", "max_per_week"):
            return None  # blank = no limit
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise AmenityError(f"{name.replace('_', ' ')} must be a whole number") from exc


def update_from_form(db: Session, row: Amenity, form) -> list[str]:
    """Apply the edit form. Returns what changed, for the audit log."""
    before = _config(row) | {"enabled": row.enabled}
    spaces = _parse_spaces(form.get("spaces", ""))
    removed = {s["slug"] for s in row.spaces or []} - {s["slug"] for s in spaces}
    busy = removed & _booked_slugs(db, row.key)
    if busy:
        raise AmenityError(
            f"{', '.join(sorted(busy))} has upcoming bookings, so it can't be removed. "
            "Cancel them first, or turn the amenity off."
        )
    defaults = Rules()
    rules = {}
    for name in RULE_NAMES:
        value = _rule_value(name, form.get(name, ""))
        if value != getattr(defaults, name):
            rules[name] = value
    row.label = (form.get("label") or "").strip() or row.key
    row.description = (form.get("description") or "").strip()
    row.notes = [n.strip() for n in (form.get("notes") or "").splitlines() if n.strip()]
    row.spaces = spaces
    row.rules = rules
    row.enabled = form.get("enabled") in ("1", "on", "true")
    _check_all(db, row)
    after = _config(row) | {"enabled": row.enabled}
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def move(db: Session, row: Amenity, step: int) -> None:
    rows = _ordered(db)
    i = rows.index(row)
    j = max(0, min(len(rows) - 1, i + step))
    rows.insert(j, rows.pop(i))
    for n, r in enumerate(rows):
        r.position = n


def export(db: Session) -> dict:
    out = {}
    for row, group in zip(_ordered(db), _groups(_ordered(db)), strict=True):
        cfg = to_config(group)
        if not row.enabled:
            cfg["enabled"] = False
        out[row.key] = cfg
    return out


def import_data(db: Session, data) -> tuple[list[str], list[str]]:
    """Add or replace amenities by key from the export format. Amenities the data leaves
    out are kept as they are. Returns (added, replaced)."""
    if not isinstance(data, dict) or not data:
        raise AmenityError("Paste a JSON object of amenities, like the one Export gives.")
    existing = {r.key: r for r in _ordered(db)}
    rows = dict(existing)
    added, replaced = [], []
    position = max((r.position for r in existing.values()), default=-1) + 1
    for key, cfg in data.items():
        if not isinstance(cfg, dict):
            raise AmenityError(f"[{key!r}] must be an object")
        unknown = set(cfg) - IMPORT_KEYS
        if unknown:
            raise AmenityError(f"[{key!r}]: unknown setting(s) {sorted(unknown)}")
        spaces = cfg.get("spaces")
        if not isinstance(spaces, dict):
            raise AmenityError(f"[{key!r}]: 'spaces' must map slugs to names")
        row = rows.get(key)
        if row is None:
            row = Amenity(key=str(key), position=position)
            position += 1
            added.append(str(key))
        else:
            replaced.append(str(key))
            removed = {s["slug"] for s in row.spaces or []} - set(spaces)
            busy = removed & _booked_slugs(db, row.key)
            if busy:
                raise AmenityError(
                    f"[{key!r}]: {', '.join(sorted(busy))} has upcoming bookings, "
                    "so it can't be removed."
                )
        row.label = str(cfg.get("label") or key)
        row.description = str(cfg.get("description", ""))
        row.notes = cfg.get("notes", [])
        row.spaces = [{"slug": s, "name": n} for s, n in spaces.items()]
        row.rules = {k: v for k, v in cfg.items() if k in RULE_NAMES}
        row.enabled = cfg.get("enabled", True) is not False
        rows[key] = row
    ordered = sorted(rows.values(), key=lambda r: (r.position, r.id or 0))
    _groups(ordered)
    for row in rows.values():
        if row.id is None:
            db.add(row)
    db.flush()
    return added, replaced
