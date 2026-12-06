"""The read use cases an API or MCP client calls: each returns plain views, and each
shows a person only what the web pages would show them."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.config import get_settings
from app.models import Duty, Event
from app.permissions import Role
from app.services import documents as doc_service
from app.services import reservations as reservation_service
from app.usecases import calendar, documents, duties, reservations
from app.usecases.base import Actor, NotAllowed, NotFound, UseCaseError

TZ = ZoneInfo(get_settings().hoa_timezone)
MONDAY = date(2027, 3, 1)  # a Monday
SIX_AM = datetime(2027, 3, 1, 6, tzinfo=TZ)


@pytest.fixture
def people(make_user):
    return {
        "admin": make_user(Role.ADMIN, "admin@example.com"),
        "board": make_user(Role.BOARD, "board@example.com", name="Pat Board"),
        "manager": make_user(Role.MANAGEMENT, "manager@example.com"),
        "owner": make_user(Role.HOMEOWNER, "owner@example.com"),
    }


@pytest.fixture
def library(db, people):
    def add(title: str, text: str, roles: list[str]):
        return doc_service.create_document(
            db,
            uploader=people["admin"],
            title=title,
            description="",
            filename=f"{title}.txt",
            data=text.encode(),
            declared_type="text/plain",
            roles=roles,
        )

    rules = add(
        "Pool rules", "The pool opens at 10 AM. Guests swim with an owner.", ["homeowner", "board"]
    )
    minutes = add("Executive session", "The pool contractor dispute was discussed.", ["board"])
    db.commit()
    return {"rules": rules.id, "minutes": minutes.id}


def test_owners_list_and_search_only_what_is_shared_with_them(db, people, library, monkeypatch):
    monkeypatch.setattr(get_settings(), "retrieval", "keyword")
    owner, board = Actor(people["owner"]), Actor(people["board"])

    assert [d.title for d in documents.list_documents(db, owner)] == ["Pool rules"]
    assert {d.title for d in documents.list_documents(db, board)} == {
        "Pool rules",
        "Executive session",
    }
    assert documents.get_document(db, owner, library["rules"]).filename == "Pool rules.txt"
    with pytest.raises(NotFound):
        documents.get_document(db, owner, library["minutes"])

    found = documents.search(db, owner, "pool")
    assert found and {p.document_id for p in found} == {library["rules"]}
    assert library["minutes"] in {p.document_id for p in documents.search(db, board, "pool")}


def test_search_needs_words_and_a_sensible_limit(db, people):
    owner = Actor(people["owner"])
    with pytest.raises(UseCaseError) as exc:
        documents.search(db, owner, "   ")
    assert exc.value.code == "invalid"
    with pytest.raises(UseCaseError):
        documents.search(db, owner, "pool", limit=500)


def test_calendar_lists_each_date_in_local_time(db, people):
    db.add(
        Event(
            title="Board meeting",
            kind="board_meeting",
            starts_on=date(2027, 3, 1),
            start_time=time(19),
            end_time=time(20, 30),
            repeat="weekly",
            skipped=["2027-03-08"],
            location="Clubhouse",
        )
    )
    db.commit()
    dates = calendar.upcoming(db, Actor(people["owner"]), days=20, today=MONDAY)
    assert [d.day for d in dates] == [date(2027, 3, 1), date(2027, 3, 15)]
    first = dates[0]
    assert (first.start_time, first.end_time, first.location) == (
        time(19),
        time(20, 30),
        "Clubhouse",
    )
    assert first.timezone == get_settings().hoa_timezone and first.repeats
    with pytest.raises(UseCaseError):
        calendar.upcoming(db, Actor(people["owner"]), days=0)


def test_open_times_leave_out_bookings_and_the_past(db, people):
    owner = Actor(people["owner"])
    reservation_service.book(
        db,
        user=people["board"],
        space="tennis",
        start=datetime(2027, 3, 1, 9, tzinfo=TZ),
        minutes=60,
        now=SIX_AM,
    )
    db.commit()

    tennis = next(a for a in reservations.amenities(db, owner) if a.key == "tennis")
    assert tennis.rules and tennis.booking_minutes

    day = reservations.open_times(db, owner, "tennis", MONDAY, now=SIX_AM)
    starts = [(w.start.time(), w.end.time()) for w in day.windows]
    assert all(w.start.tzinfo is not None for w in day.windows)
    assert all(not (s < time(10) and e > time(9)) for s, e in starts)  # the 9 o'clock booking
    assert all(s >= time(6) for s, _ in starts)  # nothing before now
    assert any(e == time(9) for _, e in starts) and any(s == time(10) for s, _ in starts)

    with pytest.raises(NotFound):
        reservations.open_times(db, owner, "moon", MONDAY, now=SIX_AM)


def test_my_bookings_are_my_households(db, people):
    owner = people["owner"]
    reservation_service.book(
        db,
        user=owner,
        space="tennis",
        start=datetime(2027, 3, 2, 9, tzinfo=TZ),
        minutes=60,
        now=SIX_AM,
    )
    db.commit()
    mine = reservations.mine(db, Actor(owner), now=SIX_AM)
    assert [(b.space.slug, b.start, b.status) for b in mine] == [
        ("tennis", datetime(2027, 3, 2, 9, tzinfo=TZ), "confirmed")
    ]
    assert mine[0].end - mine[0].start == timedelta(hours=1)
    assert reservations.mine(db, Actor(people["board"]), now=SIX_AM) == ()
    with pytest.raises(NotAllowed):
        reservations.mine(db, Actor(people["manager"]), now=SIX_AM)


def test_duties_are_for_the_board_and_management(db, people):
    duty = Duty(
        title="File the annual report",
        owners=["board", "board@example.com"],
        first_due=date(2027, 3, 10),
        repeat="none",
        hard_deadline=True,
    )
    late = Duty(
        title="Renew insurance", owners=["management"], first_due=date(2027, 2, 20), repeat="none"
    )
    duty.tracked_from = late.tracked_from = date(2027, 1, 1)
    db.add_all([duty, late])
    db.commit()

    due = duties.upcoming(db, Actor(people["manager"]), days=30, today=MONDAY)
    assert [(d.title, d.due, d.overdue) for d in due] == [
        ("Renew insurance", date(2027, 2, 20), True),
        ("File the annual report", date(2027, 3, 10), False),
    ]
    assert due[1].hard_deadline and "Pat Board" in due[1].owners
    with pytest.raises(NotAllowed) as exc:
        duties.upcoming(db, Actor(people["owner"]), today=MONDAY)
    assert exc.value.code == "not_allowed"
