"""Light or dark pages, each person's own choice (app/appearance.py,
app/usecases/appearance.py): kept on their account so it shows on every device they sign
in on, set from the top bar or the account page, and "Same as this device" by default."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.main import create_app
from app.models import User
from app.permissions import Role
from app.usecases import appearance
from app.usecases.base import Actor, UseCaseError
from tests.conftest import Client

CSS = (Path(__file__).parents[1] / "app/static/app.css").read_text()


def _colours(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", block))


def _theme_of(page: str) -> str | None:
    m = re.search(r'<html lang="en"(?: data-theme="(\w+)")?>', page)
    assert m, "no <html> tag"
    return m.group(1)


def _pressed(page: str) -> list[str]:
    header = page.split("</header>")[0]
    return re.findall(r'value="(\w+)" aria-pressed="true"', header)


def test_pages_follow_the_device_until_a_person_chooses(client_for, client):
    assert _theme_of(client.get("/login").text) is None  # signed out: the device's setting
    owner = client_for(Role.HOMEOWNER)
    page = owner.get("/").text
    assert _theme_of(page) is None
    assert _pressed(page) == ["device"]


def test_the_top_bar_switch_keeps_the_choice_on_the_account(client_for, db):
    owner = client_for(Role.HOMEOWNER)
    resp = owner.post_form("/account/appearance", {"appearance": "light", "next": "/documents"})
    assert resp.status_code == 303 and resp.headers["location"] == "/documents"
    db.expire_all()
    assert db.get(User, owner.user.id).appearance == "light"
    page = owner.get("/documents").text
    assert _theme_of(page) == "light" and _pressed(page) == ["light"]

    # The same person on another device sees the same choice.
    with Client(create_app()) as other:
        other.login(owner.user.email)
        assert _theme_of(other.get("/").text) == "light"

    owner.post_form("/account/appearance", {"appearance": "dark", "next": "/"})
    assert _theme_of(owner.get("/").text) == "dark"
    owner.post_form("/account/appearance", {"appearance": "device", "next": "/"})
    assert _theme_of(owner.get("/").text) is None


def test_the_account_page_offers_the_three_choices(client_for):
    board = client_for(Role.BOARD)
    page = board.get("/account").text
    assert "Light or dark pages" in page
    for name in ("light", "dark", "device"):
        assert f'name="appearance" value="{name}"' in page
    assert 'value="device" checked' in page
    resp = board.post_form(
        "/account/appearance", {"appearance": "dark", "next": "/account#appearance"}
    )
    assert resp.headers["location"] == "/account#appearance"
    assert 'value="dark" checked' in board.get("/account").text


@pytest.mark.parametrize("role", [Role.ADMIN, Role.BOARD, Role.MANAGEMENT, Role.HOMEOWNER])
def test_everyone_signed_in_picks_their_own(client_for, db, role):
    person = client_for(role)
    other = client_for(Role.HOMEOWNER, "neighbour@example.com")
    person.post_form("/account/appearance", {"appearance": "light", "next": "/"})
    db.expire_all()
    assert db.get(User, person.user.id).appearance == "light"
    assert db.get(User, other.user.id).appearance == "device"  # nobody else's changes


def test_an_unknown_choice_or_a_link_elsewhere_is_refused(client_for, db, make_user):
    owner = client_for(Role.HOMEOWNER)
    resp = owner.post_form("/account/appearance", {"appearance": "neon", "next": "//evil.example"})
    assert resp.status_code == 303 and resp.headers["location"] == "/account#appearance"
    db.expire_all()
    assert db.get(User, owner.user.id).appearance == "device"
    with pytest.raises(UseCaseError, match="Pick Light, Dark"):
        appearance.choose(db, Actor(make_user(Role.BOARD, "b9@example.com")), choice="sepia")


def test_only_someone_signed_in_chooses(client):
    resp = client.post("/account/appearance", data={"appearance": "dark"}, follow_redirects=False)
    assert resp.status_code in (303, 401, 403)


def test_a_chosen_dark_matches_the_devices_dark_and_a_chosen_light_stays_light():
    forced = CSS.split(':root[data-theme="dark"] {', 1)[1].split("}", 1)[0]
    media = CSS.split("@media (prefers-color-scheme: dark)")[1].split("}\n}", 1)[0]
    assert _colours(forced) == _colours(media) and len(_colours(forced)) > 20
    assert "color-scheme: dark" in forced
    assert ':root[data-theme="light"] { color-scheme: light; }' in CSS
    assert ':root:not([data-theme="light"]) {' in media  # a chosen light wins over a dark phone
