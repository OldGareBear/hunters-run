"""The icon beside each HOA's name in the top bar (app/brand_icons.py,
app/usecases/portal_look.py): the portal's logo unless the HOA picks another, set by
administrators."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app import brand_icons, communities
from app.config import base_settings, get_settings, with_overrides
from app.models import AuditLog, Community
from app.permissions import Role
from app.tenancy import for_community
from app.usecases import portal_look
from app.usecases.base import Actor, NotAllowed, UseCaseError


def test_every_icon_is_a_self_contained_drawing_hidden_from_screen_readers():
    assert brand_icons.DEFAULT in brand_icons.BY_NAME
    assert brand_icons.CHOICES[-1] == brand_icons.NONE
    for icon in brand_icons.ICONS:
        drawing = brand_icons.svg(icon.name)
        assert drawing.startswith("<svg ") and drawing.endswith("</svg>")
        assert 'aria-hidden="true"' in drawing
        assert ("currentColor" in drawing) != icon.logo  # line drawings follow the theme
        assert "<script" not in drawing and "href" not in drawing and " id=" not in drawing
    assert brand_icons.svg(brand_icons.NONE) == ""
    assert brand_icons.svg("nonsense") == ""


def test_the_setting_takes_only_a_known_icon():
    assert base_settings().topbar_icon == "logo"
    assert with_overrides(base_settings(), {"topbar_icon": " Tree "}).topbar_icon == "tree"
    assert with_overrides(base_settings(), {"topbar_icon": ""}).topbar_icon == "logo"
    with pytest.raises(ValueError, match="TOPBAR_ICON"):
        with_overrides(base_settings(), {"topbar_icon": "crescent"})


def test_the_top_bar_shows_the_portals_logo_by_default(client):
    page = client.get("/login").text
    assert 'class="brand-icon brand-logo"' in page
    assert brand_icons.BY_NAME["logo"].body in page


def test_an_administrator_picks_the_icon_on_the_setup_page(client_for, db):
    admin = client_for(Role.ADMIN)
    page = admin.get("/setup").text
    assert "An icon beside your HOA" in page
    for name in brand_icons.CHOICES:
        assert f'value="{name}"' in page
    assert 'value="logo" checked' in page

    resp = admin.post_form("/setup/top-bar-icon", {"icon": "tree"})
    assert resp.status_code == 303 and resp.headers["location"].endswith("/setup#look")
    db.expire_all()
    assert db.get(Community, 1).settings["topbar_icon"] == "tree"
    assert get_settings().topbar_icon == "tree"
    page = admin.get("/setup").text
    assert 'value="tree" checked' in page
    assert brand_icons.BY_NAME["tree"].body in page.split("</header>")[0]
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "community.topbar_icon"))
    assert entry.details == {"icon": "tree", "was": "logo"} and entry.actor_id == admin.user.id

    admin.post_form("/setup/top-bar-icon", {"icon": "none"})
    header = admin.get("/setup").text.split("</header>")[0]
    assert "brand-icon" not in header


def test_only_administrators_change_the_icon(client_for, db, make_user):
    for role in (Role.BOARD, Role.MANAGEMENT, Role.HOMEOWNER):
        assert client_for(role).post_form("/setup/top-bar-icon", {"icon": "sun"}).status_code == 403
    board = Actor(make_user(Role.BOARD, "b2@example.com"))
    with pytest.raises(NotAllowed):
        portal_look.top_bar_icon(board)
    with pytest.raises(NotAllowed):
        portal_look.set_top_bar_icon(db, board, name="sun")
    db.expire_all()
    assert "topbar_icon" not in (db.get(Community, 1).settings or {})


def test_an_unknown_icon_is_refused(db, make_user):
    admin = Actor(make_user(Role.ADMIN, "a2@example.com"))
    with pytest.raises(UseCaseError, match="Pick one of the icons"):
        portal_look.set_top_bar_icon(db, admin, name="crescent")


def test_each_hoa_keeps_its_own_icon(db, make_user):
    db.add(
        Community(
            id=2,
            slug="oak-hill",
            name="Oak Hill HOA",
            settings={"base_url": "https://oakhill.example.org"},
        )
    )
    db.commit()
    communities.clear_cache()
    admin = Actor(make_user(Role.ADMIN, "a3@example.com"))
    portal_look.set_top_bar_icon(db, admin, name="flower")  # the first HOA
    with for_community(2):
        assert get_settings().topbar_icon == "logo"  # not borrowed from the first HOA
    assert get_settings().topbar_icon == "flower"
