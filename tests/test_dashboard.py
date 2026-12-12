"""The home page people land on: each role sees the widgets its permissions allow, and
nothing a widget shows is more than the page behind it would show them."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    BoardMeeting,
    Conversation,
    Duty,
    DutyInstance,
    Event,
    HeadStart,
    HeadStartItem,
    Reservation,
)
from app.permissions import Role
from app.services import documents as doc_service
from app.services import duties as duty_service
from app.services import reservations as booking_service
from app.services.reservations import tz
from app.usecases import dashboard
from app.usecases import polls as poll_uc
from app.usecases.base import Actor

NOW = datetime.now(UTC)


def _today():
    return NOW.astimezone(tz()).date()


@pytest.fixture
def people(make_user):
    return {
        "admin": make_user(Role.ADMIN, "admin@example.com"),
        "board": make_user(Role.BOARD, "board@example.com", name="Pat Board"),
        "other_board": make_user(Role.BOARD, "lee@example.com", name="Lee Board"),
        "manager": make_user(Role.MANAGEMENT, "manager@example.com"),
        "owner": make_user(Role.HOMEOWNER, "owner@example.com", name="Sam Owner"),
    }


def _booking(db, user, days, status="confirmed", space="tennis"):
    group, _ = booking_service.find_space(space)
    start = datetime.combine(_today() + timedelta(days=days), time(10), tz())
    r = Reservation(
        amenity_group=group.key,
        space=space,
        user_id=user.id,
        household=user.household,
        starts_at=start.astimezone(UTC),
        ends_at=(start + timedelta(hours=1)).astimezone(UTC),
        status=status,
    )
    db.add(r)
    db.commit()
    return r


@pytest.fixture
def community(db, people):
    today = _today()
    db.add(
        Event(
            title="Open board meeting",
            kind="board_meeting",
            starts_on=today + timedelta(days=3),
            start_time=time(19),
            end_time=time(20),
            repeat="none",
            location="Clubhouse",
        )
    )
    secret = datetime.combine(today + timedelta(days=5), time(19, 15), tz())
    db.add(
        BoardMeeting(
            key="internal|1",
            title="Board meeting, internal",
            starts_at=secret.astimezone(UTC),
            ends_at=(secret + timedelta(hours=1)).astimezone(UTC),
            online_link="https://meet.example/board-only",
        )
    )
    mine = Duty(
        title="Approve the insurance renewal",
        owners=["board@example.com"],
        first_due=today - timedelta(days=4),
        repeat="none",
        hard_deadline=True,
    )
    theirs = Duty(
        title="Walk the property",
        owners=["management"],
        first_due=today + timedelta(days=6),
        repeat="none",
    )
    far = Duty(
        title="Plan the annual meeting", owners=["board"], first_due=today + timedelta(days=60)
    )
    for d in (mine, theirs, far):
        d.tracked_from = today - timedelta(days=30)
    db.add_all([mine, theirs, far])
    db.flush()
    head = HeadStart(duty_id=far.id, due=far.first_due, recipe="budget", status="ready")
    head.items = [
        HeadStartItem(kind="email", title="Note to owners", status="proposed"),
        HeadStartItem(kind="file", title="Draft budget", status="proposed"),
        HeadStartItem(kind="note", title="Already handled", status="sent"),
    ]
    db.add(head)
    db.add(Conversation(user_id=people["owner"].id, title="Pool hours"))
    db.commit()
    for title, roles in (
        ("Pool rules", ["homeowner", "board"]),
        ("Executive session", ["board"]),
        ("Email: Pool bid", ["homeowner", "board"]),
    ):
        doc = doc_service.create_document(
            db,
            uploader=people["admin"],
            title=title,
            description="",
            filename=f"{title}.txt",
            data=b"words",
            declared_type="text/plain",
            roles=roles,
        )
        if title.startswith("Email:"):  # a board email thread, shared with residents
            doc.source, doc.source_id, doc.source_rev = "email", "thread:k1", "k1"
    db.commit()
    _booking(db, people["owner"], 2)
    _booking(db, people["board"], 3, status="pending", space="clubhouse")
    return {"mine": mine, "theirs": theirs}


def test_owners_see_their_own_world_and_nothing_of_the_boards(db, people, community):
    dash = dashboard.home(db, Actor(people["owner"]), now=NOW)

    assert dash.name == "Sam Owner"
    assert dash.hunter is not None and [c.title for c in dash.hunter.recent] == ["Pool hours"]
    assert [h.title for h in dash.coming_up] == ["Open board meeting"]
    assert [b.space.slug for b in dash.bookings] == ["tennis"]
    assert [d.title for d in dash.new_documents] == ["Pool rules"]
    # Board and management widgets are left out altogether, not shown empty.
    assert dash.duties is None
    assert dash.prepared is None
    assert dash.booking_requests is None


def test_the_board_sees_its_own_meetings_duties_and_what_hunter_prepared(db, people, community):
    dash = dashboard.home(db, Actor(people["board"]), now=NOW)

    titles = [h.title for h in dash.coming_up]
    assert titles == ["Open board meeting", "Board meeting, internal"]
    assert dash.coming_up[1].board_only and dash.coming_up[1].event_id is None

    duties = dash.duties
    assert [d.title for d in duties.overdue] == ["Approve the insurance renewal"]
    assert duties.overdue[0].yours and duties.overdue[0].hard_deadline
    assert [(d.title, d.yours) for d in duties.due_soon] == [("Walk the property", False)]
    assert duties.yours_total == 1 and duties.days == dashboard.DUTY_DAYS

    assert [(p.duty_title, p.waiting) for p in dash.prepared] == [("Plan the annual meeting", 2)]
    assert dash.booking_requests is None  # the board doesn't decide booking requests
    assert [b.status for b in dash.bookings] == ["pending"]  # its own request
    # The board's email is for Hunter and automations to read, not a feed to watch.
    assert {d.title for d in dash.new_documents} == {"Pool rules", "Executive session"}

    # Another board member sees the same duties, none of them theirs.
    other = dashboard.home(db, Actor(people["other_board"]), now=NOW).duties
    assert other.yours_total == 0


def test_management_sees_requests_and_duties_but_not_the_boards_meetings(db, people, community):
    dash = dashboard.home(db, Actor(people["manager"]), now=NOW)

    assert [r.space.slug for r in dash.booking_requests] == ["clubhouse"]
    assert dash.bookings is None  # management doesn't book
    assert [h.title for h in dash.coming_up] == ["Open board meeting"]
    assert dash.prepared is None
    assert [(d.title, d.yours) for d in dash.duties.due_soon] == [("Walk the property", True)]


def test_a_done_duty_leaves_the_dashboard(db, people, community):
    mine = community["mine"]
    db.add(DutyInstance(duty_id=mine.id, due=mine.first_due, completed_by_id=people["board"].id))
    db.commit()
    assert dashboard.home(db, Actor(people["board"]), now=NOW).duties.overdue == ()


def test_polls_waiting_and_results_just_in(db, people):
    board = people["board"]
    week = (_today() + timedelta(days=7)).isoformat()
    open_id = poll_uc.create_poll(
        db, Actor(board), question="Repaint the clubhouse?", options=["Yes", "No"],
        closes_on=week, closes_time="20:00", publish=True,
    ).id  # fmt: skip
    closed_id = poll_uc.create_poll(
        db, Actor(board), question="Add a dog run?", options=["Yes", "No"],
        closes_on=week, closes_time="20:00", publish=True,
    ).id  # fmt: skip
    from app.models import Poll

    db.get(Poll, closed_id).closes_at = NOW - timedelta(days=1)
    db.commit()

    dash = dashboard.home(db, Actor(people["owner"]), now=NOW)
    assert [p.id for p in dash.polls_to_vote] == [open_id]
    assert [p.id for p in dash.poll_results] == [closed_id]
    # A month later the result no longer counts as news.
    later = dashboard.home(db, Actor(people["owner"]), now=NOW + timedelta(days=30))
    assert closed_id not in [p.id for p in later.poll_results]


def test_empty_parts_are_empty_not_missing(db, people):
    dash = dashboard.home(db, Actor(people["manager"]), now=NOW)
    assert dash.booking_requests == ()
    assert dash.duties is not None and dash.duties.overdue == dash.duties.due_soon == ()
    assert dash.coming_up == () and dash.new_documents == ()


# --- The page ------------------------------------------------------------------------------


def test_signing_in_lands_on_the_dashboard(client, people):
    resp = client.login("owner@example.com")
    assert resp.headers["location"] == "/"
    page = client.get("/").text
    assert "Hi, Sam Owner" in page
    assert 'action="/chat"' in page  # the Ask Hunter box
    assert "Duties" not in page.split("<main", 1)[1]


def test_each_role_gets_a_page_with_its_widgets(client_for, db, community):
    owner = client_for(Role.HOMEOWNER, "o2@example.com").get("/").text
    assert "Your bookings" in owner and "Board only" not in owner
    assert "meet.example/board-only" not in owner and "Executive session" not in owner

    board = client_for(Role.BOARD, "b2@example.com").get("/").text
    assert "Board only" in board and "meet.example/board-only" in board
    assert "Approve the insurance renewal" in board and "Prepared by Hunter" in board
    assert "Booking requests" not in board

    manager = client_for(Role.MANAGEMENT, "m2@example.com").get("/").text
    assert "Booking requests" in manager and "Your bookings" not in manager
    assert "Board only" not in manager and "Prepared by Hunter" not in manager


def test_done_on_the_dashboard_marks_the_duty_done(client_for, db, community):
    board = client_for(Role.BOARD, "b3@example.com")
    mine = community["mine"]
    resp = board.post_form(f"/home/duties/{mine.id}/done", {"due": mine.first_due.isoformat()})
    assert resp.status_code == 303 and resp.headers["location"] == "/#duties"
    db.expire_all()
    assert db.scalar(select(DutyInstance).where(DutyInstance.duty_id == mine.id)) is not None
    assert "Marked" in board.get("/").text

    owner = client_for(Role.HOMEOWNER, "o3@example.com")
    resp = owner.post_form(f"/home/duties/{mine.id}/done", {"due": mine.first_due.isoformat()})
    assert resp.status_code == 403
    assert board.post_form(f"/home/duties/{mine.id}/done", {"due": "soon"}).status_code == 400


def test_duty_ownership_follows_email_group_and_office(people):
    board = people["board"]
    assert duty_service.is_for(["BOARD@example.com"], board)
    assert duty_service.is_for(["board"], board)
    assert not duty_service.is_for(["management"], board)
    board.offices = ["treasurer"]
    assert duty_service.is_for(["office:treasurer"], board)
    assert not duty_service.is_for(["office:secretary"], board)
