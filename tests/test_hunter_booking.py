"""Hunter looks up open times and gets bookings ready; only the person's press books."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models import ChatMessage, Reservation
from app.permissions import Role
from app.rag.llm import Answer
from app.services import chat as chat_service
from app.services import reservations as svc
from app.services.booking_tools import BookingTools
from tests.test_units import SOURCES, _fake_anthropic, _llm_with

MONDAY_6AM = datetime(2027, 3, 1, 6, tzinfo=svc.tz())


def tools(db, user, now=MONDAY_6AM) -> BookingTools:
    return BookingTools(db, user, now=now)


def test_open_times_leave_out_bookings(db, make_user):
    a = make_user(Role.HOMEOWNER, "a@example.com")
    svc.book(db, user=a, space="tennis", start=MONDAY_6AM.replace(hour=9), minutes=90,
             now=MONDAY_6AM)  # fmt: skip
    db.commit()
    text, err = tools(db, a).run("check_open_times", {"space": "tennis", "date": "2027-03-01"})
    assert not err
    assert text.startswith("Tennis court, Monday, March 1: free 7:00 AM to 9:00 AM, 10:30 AM")
    far, _ = tools(db, a).run("check_open_times", {"space": "tennis", "date": "2027-04-01"})
    assert "can't be booked" in far


def test_proposing_checks_the_rules_and_books_nothing(db, make_user):
    a = make_user(Role.HOMEOWNER, "a@example.com")
    t = tools(db, a)
    text, err = t.run(
        "propose_booking", {"space": "tennis", "start": "2027-03-02T17:00", "minutes": 60}
    )
    assert not err and "Nothing is booked until they press it" in text
    assert t.proposals == [
        {
            "kind": "booking",
            "space": "tennis",
            "space_name": "Tennis court",
            "start": "2027-03-02T17:00",
            "minutes": 60,
            "purpose": "",
            "when": svc.fmt_when(
                datetime(2027, 3, 2, 17, tzinfo=svc.tz()), datetime(2027, 3, 2, 18, tzinfo=svc.tz())
            ),
            "approval": False,
        }
    ]
    assert db.scalars(select(Reservation)).all() == []
    for args, why in [
        ({"space": "tennis", "start": "2027-03-02T17:15", "minutes": 60}, "every 30 minutes"),
        ({"space": "tennis", "start": "2027-03-02T22:00", "minutes": 60}, "open"),
        ({"space": "tennis", "start": "2027-03-02T17:00", "minutes": "60"}, "whole number"),
        ({"space": "moon", "start": "2027-03-02T17:00", "minutes": 60}, "no bookable space"),
        ({"space": "clubhouse", "start": "2027-04-02T17:00", "minutes": 120}, "what the booking"),
    ]:
        text, err = t.run("propose_booking", args)
        assert err and why in text, (args, text)
    assert len(t.proposals) == 1
    assert t.run("book_it_now", {}) == ("There's no tool called book_it_now.", True)


def test_management_cant_book_so_gets_no_tools(db, make_user):
    assert BookingTools.for_user(db, make_user(Role.MANAGEMENT, "m@example.com")) is None
    assert BookingTools.for_user(db, make_user(Role.HOMEOWNER, "h@example.com")) is not None


def test_only_booking_questions_reach_the_model_without_documents(db, make_user):
    t = tools(db, make_user(Role.HOMEOWNER, "a@example.com"))
    assert t.about_bookings("Is the tennis court free Friday at 5?")
    assert t.about_bookings("Can I get the clubhouse on the 12th?")
    assert not t.about_bookings("Can I keep chickens?")


def _msg(stop, content, out=10):
    return SimpleNamespace(
        stop_reason=stop,
        model="claude-haiku-5-5",
        usage=SimpleNamespace(input_tokens=100, output_tokens=out),
        content=content,
    )


def test_anthropic_tool_loop(db, make_user):
    a = make_user(Role.HOMEOWNER, "a@example.com")
    t = tools(db, a)
    first = _msg(
        "tool_use",
        [
            SimpleNamespace(
                type="tool_use",
                id="t1",
                name="propose_booking",
                input={"space": "tennis", "start": "2027-03-02T17:00", "minutes": 60},
            )
        ],
    )
    final = _msg("end_turn", [SimpleNamespace(type="text", text="Press Book it below.")])
    replies = iter([first, final])
    calls = []

    class Stream:
        def __init__(self, kw):
            calls.append(kw)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter(())

        def get_final_message(self):
            return next(replies)

    client, _ = _fake_anthropic(final)
    client.beta.messages.stream = lambda **kw: Stream(kw)
    answer = _llm_with(client).answer(question="Book tennis", history=[], sources=SOURCES, tools=t)
    assert answer.text == "Press Book it below."
    assert answer.input_tokens == 200 and answer.output_tokens == 20
    assert [d["name"] for d in calls[0]["tools"]] == ["check_open_times", "propose_booking"]
    assert all(d["eager_input_streaming"] for d in calls[0]["tools"])
    assert (
        "Bookable spaces" in calls[0]["system"] and "- tennis: Tennis court." in calls[0]["system"]
    )
    result = calls[1]["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "t1"
    assert not result["is_error"] and len(t.proposals) == 1


class BookingLLM:
    """Gets tennis tomorrow at 10 ready, as the model would."""

    def answer(self, *, question, history, sources, tools=None, notes=""):
        start = (svc.local(datetime.now(svc.tz())) + timedelta(days=1)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        text, err = tools.run(
            "propose_booking",
            {"space": "tennis", "start": start.strftime("%Y-%m-%dT%H:%M"), "minutes": 60},
        )
        assert not err, text
        return Answer("It's free. Press Book it to book it.", model="fake")


@pytest.fixture
def booking_llm(monkeypatch):
    monkeypatch.setattr(chat_service, "get_llm", lambda: BookingLLM())


def test_the_book_button_books_only_when_pressed(client_for, db, booking_llm):
    owner = client_for(Role.HOMEOWNER, "o@example.com")
    resp = owner.post_form("/chat", {"question": "Book the tennis court tomorrow at 10"})
    page = owner.get(resp.headers["location"].split("#")[0]).text
    assert 'class="booking-offer"' in page and "Book it</button>" in page
    assert db.scalars(select(Reservation)).all() == []
    msg = db.scalar(select(ChatMessage).where(ChatMessage.role == "assistant"))
    assert msg.answered and msg.actions[0]["space"] == "tennis"
    a = msg.actions[0]
    pressed = owner.post_form(
        "/reservations/tennis",
        {"start": a["start"], "minutes": str(a["minutes"]), "purpose": a["purpose"]},
    )
    assert pressed.status_code == 303
    r = db.scalar(select(Reservation))
    assert r.status == "confirmed" and r.user_id == owner.user.id
