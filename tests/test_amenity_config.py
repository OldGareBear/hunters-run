"""Each HOA's amenities live in the database: the migration that moved them, the admin
pages, import and export, and the checks that keep bookings working."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.amenities import DEFAULT_AMENITIES
from app.config import get_settings
from app.models import Amenity, AuditLog, Community
from app.permissions import Role
from app.services import amenity_config as cfg
from app.services import reservations as svc
from app.tenancy import for_community


def keys() -> list[str]:
    return [g.key for g in svc.groups()]


def test_first_community_has_the_old_defaults():
    assert keys() == ["tennis", "clubhouse"]
    tennis = svc.group_by_key("tennis")
    assert tennis.rules.max_per_day == 1 and tennis.spaces == {"tennis": "Tennis court"}
    assert svc.group_by_key("clubhouse").rules.requires_approval


def test_export_round_trips_to_the_old_format(db):
    assert cfg.export(db) == DEFAULT_AMENITIES


def test_migration_moves_each_communitys_amenities(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setattr(get_settings(), "database_url", url)
    alembic = Config()
    alembic.set_main_option("script_location", str(Path(__file__).parents[1] / "migrations"))
    command.upgrade(alembic, "0011")
    own = {"pool": {"label": "Pool", "spaces": {"pool": "Pool"}, "max_minutes": 120}}
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO communities (id, slug, name, settings, created_at)"
                " VALUES (2, 'b', 'B', :s, '2026-01-01')"
            ),
            {"s": json.dumps({"amenities": json.dumps(own), "hoa_timezone": "UTC"})},
        )
    command.upgrade(alembic, "0012")
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT community_id, key, spaces, rules FROM amenities ORDER BY id")
        ).all()
        settings = conn.execute(text("SELECT settings FROM communities WHERE id = 2")).scalar()
    engine.dispose()
    assert [(r[0], r[1]) for r in rows] == [(1, "tennis"), (1, "clubhouse"), (2, "pool")]
    assert json.loads(rows[2][2]) == [{"slug": "pool", "name": "Pool"}]
    assert json.loads(rows[2][3]) == {"max_minutes": 120}
    assert json.loads(settings) == {"hoa_timezone": "UTC"}


def test_communities_keep_their_own_amenities(db):
    db.add(Community(id=2, slug="other", name="Other"))
    db.commit()
    with for_community(2):
        assert svc.groups() == []
        with type(db)(bind=db.get_bind()) as other:
            cfg.import_data(other, {"pool": {"label": "Pool", "spaces": {"pool": "Pool"}}})
            other.commit()
        cfg.clear_cache()
        assert keys() == ["pool"]
    assert keys() == ["tennis", "clubhouse"]


def test_board_edits_rules_and_bookings_follow(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    page = board.get("/admin/amenities")
    assert page.status_code == 200 and "Tennis court" in page.text
    tennis = db.scalar(select(Amenity).where(Amenity.key == "tennis"))
    form = board.get(f"/admin/amenities/{tennis.id}")
    assert 'name="max_per_day" value="1"' in form.text
    r = board.post_form(
        f"/admin/amenities/{tennis.id}",
        {
            "enabled": "1",
            "label": "Tennis courts",
            "description": "Two courts now.",
            "spaces": "tennis: Court 1\ncourt-2: Court 2",
            "notes": "No pets.",
            "open": "06:00",
            "close": "22:00",
            "slot_minutes": "30",
            "min_minutes": "60",
            "max_minutes": "120",
            "book_ahead_days": "7",
            "min_notice_minutes": "0",
            "max_upcoming": "",
            "max_per_day": "2",
            "max_per_week": "4",
            "gap_minutes": "120",
            "late_cancel_minutes": "120",
        },
    )
    assert r.status_code == 303
    group = svc.group_by_key("tennis")
    assert group.spaces == {"tennis": "Court 1", "court-2": "Court 2"}
    assert group.rules.max_minutes == 120 and group.rules.max_upcoming is None
    assert group.notes == ("No pets.",) and group.rules.open == "06:00"
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "amenity.changed"))
    assert "rules" not in entry.details["changed"] and "max_minutes" in entry.details["changed"]


def test_bad_rules_are_refused_and_nothing_changes(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    tennis = db.scalar(select(Amenity).where(Amenity.key == "tennis"))
    r = board.post_form(
        f"/admin/amenities/{tennis.id}",
        {"label": "Tennis", "spaces": "clubhouse: Taken", "min_minutes": "45", "enabled": "1"},
    )
    assert r.status_code == 400
    assert svc.group_by_key("tennis").spaces == {"tennis": "Tennis court"}


def test_homeowners_and_management_cannot_configure(client_for):
    for role in (Role.HOMEOWNER, Role.MANAGEMENT):
        c = client_for(role, f"{role.value}@example.com")
        assert c.get("/admin/amenities").status_code in (403, 404)
        assert c.post_form("/admin/amenities", {"key": "pool"}).status_code in (403, 404)


def test_a_new_amenity_starts_off_and_disabled_ones_take_no_bookings(client_for, db, make_user):
    board = client_for(Role.BOARD, "board@example.com")
    r = board.post_form("/admin/amenities", {"key": "pool", "label": "Pool"})
    assert r.status_code == 303
    assert svc.group_by_key("pool").enabled is False
    assert "Pool" not in board.get("/reservations").text
    owner = make_user(Role.HOMEOWNER, "o@example.com")
    monday = datetime(2027, 3, 1, 10, tzinfo=svc.tz())
    with pytest.raises(svc.ReservationError, match="isn't taking bookings"):
        svc.book(
            db, user=owner, space="pool", start=monday, minutes=60, now=monday - timedelta(hours=4)
        )


def test_a_booked_space_cannot_be_removed(db, make_user):
    owner = make_user(Role.HOMEOWNER, "o@example.com")
    start = svc.local(svc.utcnow()).replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(
        days=1
    )
    svc.book(
        db, user=owner, space="tennis", start=start, minutes=60, now=start - timedelta(hours=2)
    )
    db.commit()
    tennis = db.scalar(select(Amenity).where(Amenity.key == "tennis"))
    with pytest.raises(cfg.AmenityError, match="upcoming bookings"):
        cfg.update_from_form(db, tennis, {"label": "Tennis", "spaces": "court-2: Court 2"})
    db.rollback()
    with pytest.raises(cfg.AmenityError, match="upcoming bookings"):
        cfg.import_data(db, {"tennis": {"label": "T", "spaces": {"court-2": "Court 2"}}})


def test_import_adds_and_replaces_by_key(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    data = {
        "tennis": {"label": "Courts", "spaces": {"tennis": "Court 1"}, "enabled": False},
        "pool": {"label": "Pool", "spaces": {"pool": "Pool"}, "max_minutes": 120},
    }
    r = board.post_form("/admin/amenities/import", {"data": json.dumps(data)})
    assert r.status_code == 303
    assert keys() == ["tennis", "clubhouse", "pool"]
    assert svc.group_by_key("tennis").enabled is False
    exported = board.get("/admin/amenities/export").json()
    assert exported["pool"] == {"label": "Pool", "spaces": {"pool": "Pool"}, "max_minutes": 120}
    assert exported["tennis"]["enabled"] is False
    bad = board.post_form("/admin/amenities/import", {"data": '{"x": {"spaces": {"pool": "Dup"}}}'})
    assert bad.status_code == 303  # back to the page with the error; nothing saved
    assert keys() == ["tennis", "clubhouse", "pool"]


def test_moving_changes_the_order(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    club = db.scalar(select(Amenity).where(Amenity.key == "clubhouse"))
    board.post_form(f"/admin/amenities/{club.id}/move", {"step": "-1"})
    assert keys() == ["clubhouse", "tennis"]
