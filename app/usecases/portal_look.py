"""Use cases for how an HOA's portal looks: for now, the small icon beside its name in the
top bar. Administrators only, through Perm.SETUP_MANAGE, like the rest of setup.

The choice is the community's own TOPBAR_ICON setting (app/config.py), so each HOA has its
own; the drawings themselves are app/brand_icons.py.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app import brand_icons, communities
from app.audit import audit
from app.config import get_settings
from app.models import Community
from app.permissions import Perm
from app.tenancy import require_community
from app.usecases.base import Actor, Done, NotFound, UseCaseError


@dataclass(frozen=True)
class IconChoice:
    name: str
    label: str
    svg: str  # the drawing as an SVG element, "" for the name on its own


@dataclass(frozen=True)
class TopBarIcon:
    current: str
    choices: tuple[IconChoice, ...]


def top_bar_icon(actor: Actor) -> TopBarIcon:
    """The icon this HOA shows now, and every one it could pick."""
    actor.require(Perm.SETUP_MANAGE)
    choices = tuple(
        IconChoice(icon.name, icon.label, brand_icons.svg(icon.name)) for icon in brand_icons.ICONS
    ) + (IconChoice(brand_icons.NONE, "No icon, just the name", ""),)
    return TopBarIcon(current=get_settings().topbar_icon, choices=choices)


def set_top_bar_icon(db: Session, actor: Actor, *, name: str) -> Done:
    """Show this icon beside the HOA's name in the top bar, for everyone in this HOA."""
    actor.require(Perm.SETUP_MANAGE)
    name = (name or "").strip().lower()
    if name not in brand_icons.CHOICES:
        raise UseCaseError("Pick one of the icons shown.", code="unknown_icon")
    cid = require_community()
    community = db.get(Community, cid)
    if community is None:
        raise NotFound("No such community.")
    before = get_settings().topbar_icon
    overrides = {**(community.settings or {}), "topbar_icon": name}
    try:
        communities.check(db, community, overrides)
    except ValueError as exc:  # another of its settings is off; say so rather than save
        raise UseCaseError(f"Not saved: {exc}", code="bad_settings") from None
    community.settings = overrides
    audit(
        db,
        "community.topbar_icon",
        actor=actor.user,
        target_type="community",
        target_id=cid,
        ip=actor.ip,
        icon=name,
        was=before,
    )
    db.commit()
    communities.clear_cache()
    if name == brand_icons.NONE:
        return Done("The top bar shows just your HOA's name now.", cid)
    label = brand_icons.BY_NAME[name].label.lower()
    return Done(f"The top bar shows {label} beside your HOA's name now.", cid)
