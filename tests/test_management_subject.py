"""Every email to the management company starts with the community's prefix."""

import pytest

from app.config import get_settings
from app.email import outbox
from app.email.subjects import with_prefix
from app.permissions import Role


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Holiday refuse schedule", "Hunter's Run: Holiday refuse schedule"),
        ("Hunter's Run: Holiday refuse schedule", "Hunter's Run: Holiday refuse schedule"),
        ("hunter's run - gate code", "hunter's run - gate code"),
        ("Re: Hunter's Run: Gate code", "Re: Hunter's Run: Gate code"),
        ("Fwd: Holiday refuse schedule", "Hunter's Run: Fwd: Holiday refuse schedule"),
        ("  Gate   code ", "Hunter's Run: Gate code"),
    ],
)
def test_prefix_is_added_once(subject, expected):
    assert with_prefix(subject, "Hunter's Run") == expected


def test_no_prefix_leaves_the_subject_alone():
    assert with_prefix("Gate code", "  ") == "Gate code"
    assert with_prefix("Gate code", "Hunter's Run:") == "Hunter's Run: Gate code"


def test_prefix_never_makes_a_subject_too_long():
    assert len(with_prefix("x" * 300, "Hunter's Run")) == 300


def _send(db, to, cc=""):
    msg = outbox.enqueue(
        db,
        to=to,
        cc=cc,
        subject="Holiday refuse schedule",
        template="blast",
        kind="blast",
        title="t",
        body="b",
    )
    db.commit()
    return msg.subject


def test_email_to_a_management_user_carries_the_prefix(db, make_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "management_subject_prefix", "Hunter's Run")
    make_user(Role.MANAGEMENT, "manager@example.com")
    assert _send(db, "Manager@Example.com") == "Hunter's Run: Holiday refuse schedule"


def test_management_on_to_or_cc_counts(db, make_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "management_subject_prefix", "Hunter's Run")
    make_user(Role.BOARD, "board@example.com")
    make_user(Role.MANAGEMENT, "office@management.example")
    assert _send(db, "board@example.com", cc="office@management.example").startswith(
        "Hunter's Run: "
    )
    assert _send(db, "office@management.example, board@example.com").startswith("Hunter's Run: ")


def test_email_without_management_has_no_prefix(db, make_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "management_subject_prefix", "Hunter's Run")
    make_user(Role.BOARD, "board@example.com")
    make_user(Role.MANAGEMENT, "gone@example.com", active=False)
    assert _send(db, "board@example.com") == "Holiday refuse schedule"
    assert _send(db, "gone@example.com") == "Holiday refuse schedule"
    # Nor does an address no one in the Management role has, whatever the old setting said.
    monkeypatch.setenv("MANAGEMENT_NOTIFY_EMAILS", "office@management.example")
    assert _send(db, "office@management.example") == "Holiday refuse schedule"


def test_prefix_defaults_to_the_community_name(db, make_user, monkeypatch):
    make_user(Role.MANAGEMENT, "office@management.example")
    monkeypatch.setattr(get_settings(), "management_subject_prefix", "")
    monkeypatch.setattr(get_settings(), "hoa_name", "Birch Grove")
    assert _send(db, "office@management.example") == "Birch Grove: Holiday refuse schedule"


def test_each_community_sets_its_own_prefix():
    from app.config import COMMUNITY_FIELDS, NOT_INHERITED

    assert "management_subject_prefix" in COMMUNITY_FIELDS
    assert "management_subject_prefix" in NOT_INHERITED
