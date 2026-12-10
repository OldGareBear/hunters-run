"""Anonymous polls: the board drafts one and publishes it, every owner hears about it,
each household votes once, and everyone sees the results with a pie chart when it
closes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, inspect, select

from app.db import utcnow
from app.models import AuditLog, EmailMessage, Poll, PollOption, PollVoter
from app.permissions import Role
from app.routes.polls import pie
from app.services import polls as svc
from app.usecases import polls as uc
from app.usecases.base import Actor, NotAllowed, UseCaseError
from tests.conftest import link_from


def _next_week() -> str:
    return (svc.local_now() + timedelta(days=7)).date().isoformat()


def _open(db, author, question="Repaint the clubhouse?", options=("Yes", "No"), **kw):
    done = uc.create_poll(
        db,
        Actor(author),
        question=question,
        options=list(options),
        closes_on=kw.pop("closes_on", _next_week()),
        closes_time=kw.pop("closes_time", "20:00"),
        publish=kw.pop("publish", True),
        **kw,
    )
    return db.get(Poll, done.id)


def _draft(db, author, **kw):
    return _open(db, author, publish=False, **kw)


def _close(db, poll):
    """Move a poll's closing time into the past, as if its week had gone by."""
    poll.closes_at = utcnow() - timedelta(minutes=1)
    db.commit()


@pytest.fixture
def people(make_user, db):
    board = make_user(Role.BOARD, "board@example.com", "Bea Board")
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    admin = make_user(Role.ADMIN, "admin@example.com")
    manager = make_user(Role.MANAGEMENT, "office@example.com")
    quiet = make_user(Role.HOMEOWNER, "quiet@example.com")
    quiet.email_opt_out_announcements = True
    gone = make_user(Role.HOMEOWNER, "gone@example.com", active=False)
    db.commit()
    return {"board": board, "owner": owner, "admin": admin, "manager": manager,
            "quiet": quiet, "gone": gone}  # fmt: skip


# --- Opening a poll -------------------------------------------------------------------------


def test_the_board_opens_a_poll_and_every_owner_is_emailed(client_for, db, outbox, people):
    board = client_for(Role.BOARD, "chair@example.com")
    resp = board.post_form(
        "/polls",
        {
            "question": "Should we add a dog run?",
            "background": "It would go by the tennis courts.\n\nAbout $4,000.",
            "option": ["Yes", "No", "  ", "Not sure"],
            "closes_on": _next_week(),
            "closes_time": "20:00",
            "action": "publish",
        },
    )
    assert resp.status_code == 303, resp.text
    poll = db.scalar(select(Poll))
    assert resp.headers["location"] == f"/polls/{poll.id}"
    assert [o.label for o in poll.options] == ["Yes", "No", "Not sure"]
    # Households of owners and the board (admins included), active, not management.
    assert poll.eligible_count == 5  # board, owner, admin, quiet, the chair: no units
    emails = db.scalars(select(EmailMessage).where(EmailMessage.kind == "poll"))
    to = sorted(m.to_email for m in emails)
    assert to == sorted(["board@example.com", "owner@example.com", "admin@example.com",
                         "chair@example.com"])  # fmt: skip
    assert poll.emailed_count == 4  # "quiet" turned announcements off
    sent = [m for m in outbox if m.to == "owner@example.com"]
    assert sent and sent[0].subject == "New poll: Should we add a dog run?"
    assert sent[0].kind == "broadcast"
    assert "Each household gets one vote, and voting is anonymous" in sent[0].text
    assert "Background:" in sent[0].text and "About $4,000." in sent[0].text
    assert link_from(sent[0].text) == f"/polls/{poll.id}"
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "poll.opened"))
    assert entry.details["emailed"] == 4


def test_only_the_board_opens_polls(client_for, people):
    for role in (Role.HOMEOWNER, Role.MANAGEMENT):
        c = client_for(role, f"{role.value}-2@example.com")
        assert c.get("/polls/new").status_code == 403
        resp = c.post_form("/polls", {"question": "Q", "option": ["a", "b"],
                                      "closes_on": _next_week()})  # fmt: skip
        assert resp.status_code == 403


@pytest.mark.parametrize(
    ("options", "closes_on", "message"),
    [
        (["Only one"], None, "at least two answers"),
        (["Yes", "yes"], None, "listed twice"),
        (["Yes", "No"], "2020-01-01", "in the future"),
        (["Yes", "No"], "next-tuesday", "the day the poll closes"),
    ],
)
def test_a_poll_needs_a_question_two_answers_and_a_future_close(
    client_for, db, options, closes_on, message
):
    board = client_for(Role.BOARD)
    resp = board.post_form("/polls", {"question": "Fence color?", "option": options,
                                      "closes_on": closes_on or _next_week()})  # fmt: skip
    assert resp.status_code == 400
    assert message in resp.text
    assert "Fence color?" in resp.text  # what they typed is kept
    assert db.scalar(select(func.count(Poll.id))) == 0
    assert db.scalar(select(func.count(EmailMessage.id))) == 0


# --- Drafts ---------------------------------------------------------------------------------


def test_a_draft_is_saved_for_the_board_only_and_emails_no_one(client_for, db, outbox):
    board = client_for(Role.BOARD, "chair@example.com")
    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    resp = board.post_form("/polls", {"question": "Repave the lot?", "option": ["Yes", "No"],
                                      "background": "Quotes came in at $80,000.",
                                      "closes_on": _next_week()})  # fmt: skip
    assert resp.status_code == 303, resp.text
    poll = db.scalar(select(Poll))
    assert poll.published_at is None and poll.background == "Quotes came in at $80,000."
    assert db.scalar(select(func.count(EmailMessage.id))) == 0 and not outbox
    page = board.get("/polls").text
    assert "<h2>Drafts</h2>" in page and "Repave the lot?" in page
    assert "only the board can see it" in board.get(f"/polls/{poll.id}").text
    # Owners can't see it, or vote, or get a notice.
    assert "Repave the lot?" not in owner.get("/polls").text
    assert owner.get(f"/polls/{poll.id}").status_code == 404
    assert "New poll:" not in owner.get("/documents").text
    with pytest.raises(UseCaseError):
        uc.vote(db, Actor(owner.user), poll.id, poll.options[0].id)


def test_the_board_edits_a_draft_then_publishes_it(client_for, db, outbox, people):
    poll = _draft(db, people["board"])
    board = client_for(Role.BOARD, "chair@example.com")
    form = board.get(f"/polls/{poll.id}/edit").text
    assert "Repaint the clubhouse?" in form and 'value="20:00"' in form
    resp = board.post_form(f"/polls/{poll.id}/edit", {
        "question": "Repaint the clubhouse green?", "background": "Two coats.",
        "option": ["Yes", "No", "Only the trim"], "closes_on": _next_week(),
        "closes_time": "21:30"})  # fmt: skip
    assert resp.status_code == 303
    db.expire_all()
    assert poll.question == "Repaint the clubhouse green?" and poll.background == "Two coats."
    assert [o.label for o in poll.options] == ["Yes", "No", "Only the trim"]
    assert svc.close_words(poll).endswith("at 9:30 PM")
    assert not outbox

    assert client_for(Role.HOMEOWNER).post_form(f"/polls/{poll.id}/publish").status_code == 403
    resp = board.post_form(f"/polls/{poll.id}/publish")
    assert resp.status_code == 303
    db.expire_all()
    assert poll.published_at is not None and poll.eligible_count == 6  # and the homeowner
    emailed = {"board@example.com", "owner@example.com", "admin@example.com",
               "chair@example.com", "homeowner@example.com"}  # fmt: skip
    assert {m.to for m in outbox} == emailed
    assert "Two coats." in outbox[0].text
    # Published: only the closing time can change now.
    with pytest.raises(UseCaseError, match="only its closing time"):
        uc.update_poll(db, Actor(people["board"]), poll.id, question="Something else?")
    with pytest.raises(UseCaseError, match="already published"):
        uc.publish_poll(db, Actor(people["board"]), poll.id)


def test_a_draft_whose_closing_time_has_passed_cant_be_published(db, people):
    poll = _draft(db, people["board"])
    _close(db, poll)
    with pytest.raises(UseCaseError, match="closing time has passed"):
        uc.publish_poll(db, Actor(people["board"]), poll.id)
    uc.update_poll(db, Actor(people["board"]), poll.id, closes_on=_next_week())
    uc.publish_poll(db, Actor(people["board"]), poll.id)
    assert svc.is_open(db.get(Poll, poll.id))


def test_a_draft_can_be_deleted_but_a_published_poll_cant(client_for, db, people):
    draft = _draft(db, people["board"])
    published = _open(db, people["board"], question="Another?")
    board = client_for(Role.BOARD, "chair@example.com")
    assert board.post_form(f"/polls/{draft.id}/delete").headers["location"] == "/polls"
    with pytest.raises(UseCaseError, match="Only a draft"):
        uc.delete_draft(db, Actor(people["board"]), published.id)
    assert db.scalars(select(Poll.id)).all() == [published.id]


# --- Changing when a poll closes -----------------------------------------------------------


def test_the_board_moves_an_open_polls_closing_time_later_or_earlier(client_for, db, people):
    poll = _open(db, people["board"])
    board = client_for(Role.BOARD, "chair@example.com")
    page = board.get(f"/polls/{poll.id}").text
    assert "Change when it closes" in page
    later = (svc.local_now() + timedelta(days=30)).date().isoformat()
    resp = board.post_form(f"/polls/{poll.id}/edit", {"closes_on": later, "closes_time": "18:00"})
    assert resp.status_code == 303
    db.expire_all()
    assert svc.closes(poll).astimezone(svc.tz()).date().isoformat() == later
    earlier = (svc.local_now() + timedelta(days=2)).date().isoformat()
    uc.update_poll(db, Actor(people["board"]), poll.id, closes_on=earlier)
    assert svc.closes(poll).astimezone(svc.tz()).date().isoformat() == earlier
    entries = db.scalars(select(AuditLog).where(AuditLog.action == "poll.closing_changed")).all()
    assert len(entries) == 2 and entries[0].details["before"]
    # Never into the past, which would close it: Close the poll now does that.
    resp = board.post_form(f"/polls/{poll.id}/edit", {"closes_on": "2020-01-01"})
    assert resp.status_code == 400 and "in the future" in resp.text
    # Owners can't move it, and a closed poll stays closed.
    owner = client_for(Role.HOMEOWNER, "voter@example.com")
    assert owner.post_form(f"/polls/{poll.id}/edit", {"closes_on": later}).status_code == 403
    _close(db, poll)
    with pytest.raises(UseCaseError, match="has closed"):
        uc.update_poll(db, Actor(people["board"]), poll.id, closes_on=later)


# --- Voting ---------------------------------------------------------------------------------


def test_votes_are_counted_but_never_tied_to_a_person(db, people):
    poll = _open(db, people["board"])
    yes, no = poll.options
    uc.vote(db, Actor(people["owner"]), poll.id, yes.id)
    uc.vote(db, Actor(people["board"]), poll.id, no.id)
    uc.vote(db, Actor(people["admin"]), poll.id, yes.id)

    # The only record is that a household voted: no person, no choice, no time.
    columns = {c.key for c in inspect(PollVoter).columns}
    assert columns == {"id", "community_id", "poll_id", "household"}
    db.expire_all()
    assert [o.votes for o in db.scalars(select(PollOption).order_by(PollOption.position))] == [2, 1]
    assert db.scalar(select(func.count(PollVoter.id))) == 3
    # Nor does the audit log say who voted.
    assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action.like("poll.vote%"))) == 0


def test_one_vote_each(db, people):
    poll = _open(db, people["board"])
    uc.vote(db, Actor(people["owner"]), poll.id, poll.options[0].id)
    with pytest.raises(UseCaseError, match="already voted"):
        uc.vote(db, Actor(people["owner"]), poll.id, poll.options[1].id)
    db.expire_all()
    assert sum(o.votes for o in db.scalars(select(PollOption))) == 1


def test_one_vote_per_household(client_for, db, make_user, people):
    first = make_user(Role.HOMEOWNER, "first@example.com")
    first.unit = "12 Oak Lane"
    db.commit()
    other = client_for(Role.HOMEOWNER, "second@example.com")
    other.user.unit = " 12  oak lane "  # the same unit, typed differently
    db.commit()
    poll = _open(db, people["board"])
    assert poll.eligible_count == 5  # 4 people without a unit, and one shared unit
    uc.vote(db, Actor(first), poll.id, poll.options[0].id)
    with pytest.raises(UseCaseError, match="household has already voted"):
        uc.vote(db, Actor(other.user), poll.id, poll.options[1].id)
    page = other.get(f"/polls/{poll.id}").text
    assert "Your household has voted" in page and 'name="option"' not in page
    assert "New poll:" not in other.get("/documents").text
    assert "1 of 5 households voted" in page
    voter = db.scalar(select(PollVoter))
    assert voter.household == "unit:12 oak lane"  # the unit, not who in it voted


def test_a_vote_must_be_for_one_of_its_answers(db, people):
    first = _open(db, people["board"])
    other = _open(db, people["board"], question="Another?")
    with pytest.raises(UseCaseError, match="Choose one of the answers"):
        uc.vote(db, Actor(people["owner"]), first.id, other.options[0].id)
    assert db.scalar(select(func.count(PollVoter.id))) == 0


def test_management_sees_polls_but_doesnt_vote(db, people):
    poll = _open(db, people["board"])
    with pytest.raises(NotAllowed):
        uc.vote(db, Actor(people["manager"]), poll.id, poll.options[0].id)
    view = uc.get_poll(db, Actor(people["manager"]), poll.id)
    assert not view.summary.may_vote and view.choices


def test_results_stay_hidden_until_the_poll_closes(db, people, client_for):
    poll = _open(db, people["board"])
    uc.vote(db, Actor(people["owner"]), poll.id, poll.options[0].id)
    for who in ("board", "admin", "owner"):
        assert uc.get_poll(db, Actor(people[who]), poll.id).results == ()
    board = client_for(Role.BOARD, "chair@example.com")
    page = board.get(f"/polls/{poll.id}").text
    assert "1 of" in page and "Results" not in page and 'class="pie"' not in page


def test_no_votes_after_it_closes(db, people):
    poll = _open(db, people["board"])
    _close(db, poll)
    with pytest.raises(UseCaseError, match="closed"):
        uc.vote(db, Actor(people["owner"]), poll.id, poll.options[0].id)


def test_voting_on_the_page(client_for, db, people):
    poll = _open(db, people["board"])
    owner = client_for(Role.HOMEOWNER, "voter@example.com")
    page = owner.get(f"/polls/{poll.id}").text
    assert 'name="option"' in page and "Your vote is anonymous" in page
    resp = owner.post_form(f"/polls/{poll.id}/vote", {"option": str(poll.options[1].id)})
    assert resp.status_code == 303
    page = owner.get(f"/polls/{poll.id}").text
    assert "Your household has voted" in page and 'name="option"' not in page
    resp = owner.post_form(f"/polls/{poll.id}/vote", {"option": str(poll.options[0].id)})
    assert resp.status_code == 303  # back to the poll, saying they've voted
    db.expire_all()
    assert [o.votes for o in db.scalars(select(PollOption).order_by(PollOption.position))] == [0, 1]


# --- Closing and results --------------------------------------------------------------------


def test_the_board_can_close_a_poll_early_and_everyone_sees_results(client_for, db, people):
    poll = _open(db, people["board"])
    for who, i in (("owner", 0), ("admin", 0), ("board", 1)):
        uc.vote(db, Actor(people[who]), poll.id, poll.options[i].id)
    board = client_for(Role.BOARD, "chair@example.com")
    owner = client_for(Role.HOMEOWNER, "voter@example.com")
    assert owner.post_form(f"/polls/{poll.id}/close").status_code == 403
    resp = board.post_form(f"/polls/{poll.id}/close")
    assert resp.status_code == 303
    db.expire_all()
    view = uc.get_poll(db, Actor(people["manager"]), poll.id)
    assert not view.summary.is_open and view.closed_early
    assert [(r.label, r.votes, r.percent) for r in view.results] == [
        ("Yes", 2, 66.7),
        ("No", 1, 33.3),
    ]
    page = owner.get(f"/polls/{poll.id}").text
    assert "Results" in page and '<svg class="pie"' in page
    assert "67%" in page and "33%" in page and "closed early" in page
    assert db.scalar(select(AuditLog).where(AuditLog.action == "poll.closed_early"))


def test_a_closed_poll_with_no_votes_says_so(client_for, db, people):
    poll = _open(db, people["board"])
    _close(db, poll)
    page = client_for(Role.HOMEOWNER, "voter@example.com").get(f"/polls/{poll.id}").text
    assert "No one voted" in page and 'class="pie"' not in page


def test_the_pie_chart():
    def r(i, votes, total):
        return uc.Result(option_id=i, label=f"o{i}", votes=votes, percent=100 * votes / total)

    assert pie((r(1, 0, 1), r(2, 0, 1))) == []
    whole = pie((r(1, 0, 4), r(2, 4, 4)))
    assert len(whole) == 1 and whole[0].path == "" and whole[0].n == 1  # a full circle
    slices = pie((r(1, 3, 4), r(2, 1, 4)))
    assert [s.n for s in slices] == [0, 1]
    assert slices[0].path.startswith("M0 0 L0.0000 -1.0000 A1 1 0 1 1")  # 3/4: the long way
    assert " A1 1 0 0 1 " in slices[1].path
    assert slices[1].path.endswith("0.0000 -1.0000 Z")  # back round to 12 o'clock


# --- Finding polls ---------------------------------------------------------------------------


def test_the_index_lists_polls_by_year(client_for, db, people):
    old = _open(db, people["board"], question="Pool hours for 2026?")
    old.created_at = old.published_at = datetime(2025, 6, 1, 16, tzinfo=UTC)
    _close(db, old)
    _open(db, people["board"], question="Holiday party theme?")
    page = client_for(Role.MANAGEMENT, "office2@example.com").get("/polls").text
    this_year = svc.local_now().year
    assert page.index(f"<h2>{this_year}</h2>") < page.index("Holiday party theme?")
    assert page.index("Holiday party theme?") < page.index("<h2>2025</h2>")
    assert page.index("<h2>2025</h2>") < page.index("Pool hours for 2026?")
    assert "See the results" in page


def test_owners_see_a_notice_until_they_vote(client_for, db, people):
    poll = _open(db, people["board"], question="Plant more trees?")
    owner = client_for(Role.HOMEOWNER, "voter@example.com")
    page = owner.get("/documents").text
    assert "New poll:" in page and "Plant more trees?" in page
    assert '<span class="count"' in page
    owner.post_form(f"/polls/{poll.id}/vote", {"option": str(poll.options[0].id)})
    page = owner.get("/documents").text
    assert "New poll:" not in page and '<span class="count"' not in page
    # Management can't vote, so it gets no notice.
    assert "New poll:" not in client_for(Role.MANAGEMENT, "o3@example.com").get("/documents").text


# --- Apps (MCP) ---------------------------------------------------------------------------


def test_apps_can_read_polls_but_not_open_results_early(client, db, people):
    from app.usecases import access_tokens

    poll = _open(db, people["board"])
    uc.vote(db, Actor(people["owner"]), poll.id, poll.options[0].id)
    token = access_tokens.create(db, Actor(people["owner"]), name="Claude", days=30).secret

    def call(name, **arguments):
        resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },  # fmt: skip
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },  # fmt: skip
        )
        return resp.json()["result"]["structuredContent"]

    listed = call("list_polls")["polls"]
    assert listed[0]["question"] == "Repaint the clubhouse?" and listed[0]["voted"] is True
    assert call("get_poll", poll_id=poll.id)["results"] == []
    _close(db, poll)
    results = call("get_poll", poll_id=poll.id)["results"]
    assert [(r["label"], r["votes"]) for r in results] == [("Yes", 1), ("No", 0)]
