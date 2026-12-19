"""The runway on a duty's page: one occurrence of a job, step by step, with what Hunter
prepared, the board's own files, one-tap Mark done, and what later runs read."""

from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models import AuditLog, Duty, DutyInstance, HeadStart, HeadStartItem, OccurrenceFile
from app.permissions import Role
from app.services import doc_adding, duties, duty_automations, occurrences
from app.services.helpers import runs
from app.usecases import duty_steps as step_cases
from app.usecases import head_starts as hs
from app.usecases import runway as rw
from app.usecases.base import Actor, NotAllowed, UseCaseError
from tests.test_head_starts import LAST_BUDGET, FakeModel, _doc

TODAY = date(2027, 9, 1)
SHEET = b"Section,Line,2028\nGrounds,Landscaping contract,58000\nUtilities,Electric,10200\n"


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr(duties, "local_today", lambda: TODAY)


def _fields(title, owners, first_due, repeat):
    return duties.parse_fields(
        title=title, details="", owners=owners, first_due=first_due, repeat=repeat,
        hard_deadline="",
    )  # fmt: skip


@pytest.fixture
def board(make_user):
    return make_user(Role.BOARD, "treasurer@example.com", name="Terry Treasurer")


@pytest.fixture
def job(db, board):
    """Budget: the final on Dec 15, a draft step on Oct 1 and a send step on Nov 1. It
    was on the calendar last year too (Dec 15, 2026), before the portal tracked it."""
    fields = _fields("Budget", "board", "2026-12-15", "yearly")
    top = duties.save(db, fields, by=board)
    db.commit()
    a = Actor(board)
    step_cases.add_step(db, a, top.id, title="Draft budget", days=75)
    step_cases.add_step(db, a, top.id, title="Send draft to owners", days=44)
    db.refresh(top)
    return top


def _step(job, title):
    return next(s for s in job.steps if s.title == title)


def test_the_runway_lists_the_jobs_steps_in_date_order(db, board, job):
    draft = _step(job, "Draft budget")
    duty_automations.set_skill(db, draft, skill_key="budget", note="", by=board)
    db.commit()
    view = rw.runway(db, Actor(board), draft.id)
    assert view.job_title == "Budget" and view.deadline == date(2027, 12, 15)
    assert view.is_current and view.earlier == ()
    assert [(s.title, s.due) for s in view.steps] == [
        ("Draft budget", date(2027, 10, 1)),
        ("Send draft to owners", date(2027, 11, 1)),
        ("Budget", date(2027, 12, 15)),
    ]
    first = view.steps[0]
    assert first.here and not first.done and first.can_mark
    assert [(p.name, p.kind) for p in first.plans] == [("Draft next year's budget", "asked")]
    assert view.steps[2].is_job and not view.steps[2].here


def test_each_automation_says_when_it_starts(db, board, job):
    draft, send = _step(job, "Draft budget"), _step(job, "Send draft to owners")
    auto = duty_automations.set_skill(db, draft, skill_key="budget", note="", by=board)
    duty_automations.set_trigger(db, auto, {"on": "due", "days": 21})
    other = duty_automations.set_skill(db, send, skill_key="budget", note="", by=board)
    duty_automations.set_trigger(db, other, {"on": "step_done", "step": draft.id})
    db.commit()
    steps = rw.runway(db, Actor(board), job.id).steps
    (p,) = steps[0].plans
    assert (p.kind, p.day) == ("starts", date(2027, 9, 10))
    (q,) = steps[1].plans
    assert (q.kind, q.step) == ("after", "Draft budget")
    duty_automations.set_skill(db, send, skill_key="", note="", by=board)  # turned off
    db.commit()
    assert rw.runway(db, Actor(board), job.id).steps[1].plans == ()
    hs.set_paused(db, Actor(board), draft.id, paused=True)
    assert rw.runway(db, Actor(board), job.id).steps[0].plans[0].kind == "paused"
    hs.set_paused(db, Actor(board), draft.id, paused=False)
    assert rw.runway(db, Actor(board), job.id).steps[0].plans[0].kind == "starts"


def test_mark_done_from_the_runway_starts_the_next_steps_automation(db, board, job):
    draft, send = _step(job, "Draft budget"), _step(job, "Send draft to owners")
    auto = duty_automations.set_skill(db, send, skill_key="budget", note="", by=board)
    duty_automations.set_trigger(db, auto, {"on": "step_done", "step": draft.id})
    db.commit()
    done = rw.mark_done(db, Actor(board), draft.id, date(2027, 10, 1), note="Board voted.")
    assert "Marked Draft budget done for Oct 1" in done.message
    row = db.scalar(select(DutyInstance).where(DutyInstance.duty_id == draft.id))
    assert row.due == date(2027, 10, 1) and row.note == "Board voted."
    (run,) = db.scalars(select(HeadStart).where(HeadStart.automation_id == auto.id))
    assert run.due == date(2027, 11, 1)
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "duty.done"))
    assert entry.details["where"] == "runway"
    view = rw.runway(db, Actor(board), job.id)
    assert view.steps[0].done and view.steps[0].done_note == "Board voted."
    assert view.steps[1].plans[0].kind == "ran"
    rw.mark_not_done(db, Actor(board), draft.id, date(2027, 10, 1))
    assert not rw.runway(db, Actor(board), job.id).steps[0].done
    with pytest.raises(UseCaseError, match="due dates"):
        rw.mark_done(db, Actor(board), draft.id, date(2027, 10, 2))


def test_the_board_adds_a_file_to_an_occurrence(db, board, job):
    draft = _step(job, "Draft budget")
    done = rw.add_file(db, Actor(board), draft.id, date(2027, 10, 1),
                       filename="Board edits budget.csv", data=SHEET)  # fmt: skip
    assert done.message == "Added Board edits budget.csv."
    row = db.get(OccurrenceFile, done.id)
    assert (row.job_id, row.deadline, row.duty_id) == (job.id, date(2027, 12, 15), draft.id)
    assert "Landscaping contract" in row.text
    view = rw.runway(db, Actor(board), job.id)
    (f,) = view.steps[0].files
    assert f.filename == "Board edits budget.csv" and f.added_by.full_name == "Terry Treasurer"
    assert rw.download_file(db, Actor(board), f.id) == ("Board edits budget.csv", "text/csv", SHEET)
    rw.remove_file(db, Actor(board), f.id)
    assert rw.runway(db, Actor(board), job.id).steps[0].files == ()


def test_a_file_must_be_one_the_portal_reads_and_small_enough(db, board, job):
    a, due = Actor(board), date(2027, 12, 15)
    with pytest.raises(UseCaseError, match="can only read"):
        rw.add_file(db, a, job.id, due, filename="photo.heic", data=b"x")
    with pytest.raises(UseCaseError, match="over 4 MB"):
        rw.add_file(db, a, job.id, due, filename="big.txt", data=b"x" * (occurrences.MAX_BYTES + 1))
    with pytest.raises(UseCaseError, match="due dates"):
        rw.add_file(db, a, job.id, date(2027, 12, 16), filename="a.txt", data=b"x")


def test_management_neither_sees_nor_adds_files(db, board, job, make_user):
    mgr = Actor(make_user(Role.MANAGEMENT, "mgr@example.com"))
    with pytest.raises(NotAllowed):
        rw.runway(db, mgr, job.id)
    with pytest.raises(NotAllowed):
        rw.add_file(db, mgr, job.id, date(2027, 12, 15), filename="a.txt", data=b"x")


def test_a_budget_run_reads_this_times_files_and_last_times_packet(db, board, job):
    _doc(db, "2027 Budget", LAST_BUDGET, "finance.budgets")
    draft = _step(job, "Draft budget")
    auto = duty_automations.set_skill(db, draft, skill_key="budget", note="", by=board)
    db.commit()
    # Last time (the budget due Dec 15, 2026): the board sent an edited email, kept a
    # draft and set one aside, and added its adopted spreadsheet.
    last = HeadStart(duty_id=draft.id, automation_id=auto.id, due=date(2026, 10, 1),
                     recipe="budget", status="ready")  # fmt: skip
    last.items = [
        HeadStartItem(
            kind="email",
            title="Email",
            audience="board",
            status="sent",
            subject="Draft 2027 budget",
            body="We kept landscaping flat.",
        ),  # fmt: skip
        HeadStartItem(
            kind="email",
            title="Email",
            audience="board",
            status="set_aside",
            subject="Never sent",
            body="Secret words.",
        ),  # fmt: skip
        HeadStartItem(
            kind="file",
            title="Draft 2027 budget",
            status="proposed",
            data={
                "lines": [
                    {
                        "section": "Grounds",
                        "name": "Landscaping contract",
                        "proposed": 61000,
                        "basis": "flat",
                    }
                ]
            },
        ),  # fmt: skip
    ]
    db.add(last)
    db.commit()
    rw.add_file(db, Actor(board), job.id, date(2026, 12, 15),
                filename="Adopted 2027 budget.txt", data=b"Adopted: Insurance 19,250")  # fmt: skip
    rw.add_file(db, Actor(board), draft.id, date(2027, 10, 1),
                filename="Board notes.txt", data=b"Treasurer wants reserves at 45,000")  # fmt: skip
    model = FakeModel()
    hs.start(db, Actor(board), draft.id)
    (run_id,) = db.scalars(select(HeadStart.id).where(HeadStart.status == "waiting"))
    h = runs.run(db, run_id, model=model)
    assert h.status == "ready"
    prompt = model.calls[0]["prompt"]
    assert "Treasurer wants reserves at 45,000" in prompt  # this time's file
    assert "Adopted: Insurance 19,250" in prompt  # last time's file
    assert "We kept landscaping flat." in prompt  # what the board sent
    assert "Landscaping contract: proposed 61000" in prompt  # the draft it kept
    assert "Secret words." not in prompt  # set aside: not the board's
    assert "Board notes.txt (board file)" in h.items[0].data["sources"]


def test_a_run_that_reaches_anyone_but_the_board_reads_none_of_its_files(db, board):
    fields = _fields("Newsletter", board.email, "2027-09-01", "monthly")
    duty = duties.save(db, fields, by=board)
    auto = duty_automations.set_skill(db, duty, skill_key="newsletter", note="", by=board)
    db.commit()
    rw.add_file(db, Actor(board), duty.id, date(2027, 9, 1), filename="Board only.txt",
                data=b"Not for owners")  # fmt: skip
    h = duty_automations.start(db, auto, date(2027, 9, 1))
    assert occurrences.readings(db, h) == []


def test_earlier_occurrences_keep_their_own_packets(db, board, job):
    draft = _step(job, "Draft budget")
    auto = duty_automations.set_skill(db, draft, skill_key="budget", note="", by=board)
    db.add(HeadStart(duty_id=draft.id, automation_id=auto.id, due=date(2026, 10, 1),
                     recipe="budget", status="ready", summary="Last year's draft."))  # fmt: skip
    db.commit()
    view = rw.runway(db, Actor(board), job.id)
    assert view.earlier == (date(2026, 12, 15),) and view.steps[0].runs == ()
    old = rw.runway(db, Actor(board), job.id, date(2026, 12, 15))
    assert not old.is_current and old.steps[0].runs[0].summary == "Last year's draft."
    # A date that isn't one of the job's opens on the current one.
    assert rw.runway(db, Actor(board), job.id, date(2026, 12, 16)).is_current


def test_a_redo_prepares_the_date_its_packet_is_for(db, board, job):
    draft = _step(job, "Draft budget")
    duty_automations.set_skill(db, draft, skill_key="budget", note="Flat dues.", by=board)
    db.commit()
    done = hs.start(db, Actor(board), draft.id, change="Less on trees.", due=date(2028, 10, 1))
    h = db.get(HeadStart, done.id)
    assert h.due == date(2028, 10, 1) and "Less on trees." in h.note
    with pytest.raises(UseCaseError, match="due dates"):
        hs.start(db, Actor(board), draft.id, due=date(2027, 10, 2))


class _Store:
    name, kind = "Dropbox", "dropbox"

    def __init__(self):
        self.added = []

    def add_file(self, path, data):
        self.added.append((path, data))
        return SimpleNamespace(path_display=path, name=path.rsplit("/", 1)[-1])


def test_filing_a_file_among_the_documents(db, job, make_user, monkeypatch):
    admin = Actor(make_user(Role.ADMIN, "admin@example.com", name="Ada Admin"))
    store = _Store()
    target = doc_adding.Target(("Board", "Budgets"), store, "/HOA/Board/Budgets", ["board"], False)
    monkeypatch.setattr(doc_adding, "targets_for", lambda db, user: [target])
    done = rw.add_file(db, admin, job.id, date(2027, 12, 15), filename="Final.txt", data=b"Final")
    assert [f.value for f in rw.runway(db, admin, job.id).folders] == ["Board/Budgets"]
    with pytest.raises(UseCaseError, match="Choose a folder"):
        rw.file_away(db, admin, done.id, folder="Owners")
    filed = rw.file_away(db, admin, done.id, folder="Board/Budgets")
    assert "Filed Final.txt in Board / Budgets in Dropbox" in filed.message
    assert store.added == [("/HOA/Board/Budgets/Final.txt", b"Final")]
    assert db.get(OccurrenceFile, done.id).filed_path == "/HOA/Board/Budgets/Final.txt"


# --- The duty's page --------------------------------------------------------------------


def test_the_page_shows_the_runway_and_its_buttons_work(client_for, db, job):
    c = client_for(Role.BOARD, "board@example.com")
    draft = _step(job, "Draft budget")
    page = c.get(f"/duties/{draft.id}").text
    assert "This time: Budget, due Dec 15, 2027" in page
    assert page.index("Draft budget") < page.index("Send draft to owners")
    resp = c.post_form(f"/duties/{draft.id}/runway/files", {"due": "2027-10-01"},
                       files={"file": ("Edits budget.csv", SHEET, "text/csv")})  # fmt: skip
    assert resp.status_code == 303
    assert resp.headers["location"].endswith(f"/duties/{job.id}?due=2027-12-15#runway")
    row = db.scalar(select(OccurrenceFile))
    page = c.get(f"/duties/{job.id}").text
    assert "Edits budget.csv" in page
    got = c.get(f"/duties/occurrence-files/{row.id}")
    assert got.status_code == 200 and got.content == SHEET
    resp = c.post_form(f"/duties/{draft.id}/runway/done", {"due": "2027-10-01"})
    assert resp.status_code == 303
    assert db.scalar(select(DutyInstance).where(DutyInstance.duty_id == draft.id)) is not None
    assert "Marked done" in c.get(f"/duties/{job.id}").text
    c.post_form(f"/duties/{draft.id}/runway/not-done", {"due": "2027-10-01"})
    assert db.scalar(select(DutyInstance).where(DutyInstance.duty_id == draft.id)) is None


def test_management_doesnt_see_the_runway(client_for, db, job):
    board_client = client_for(Role.BOARD, "board@example.com")
    board_client.post_form(f"/duties/{job.id}/runway/files", {"due": "2027-12-15"},
                           files={"file": ("a.txt", b"hello", "text/plain")})  # fmt: skip
    row = db.scalar(select(OccurrenceFile))
    c = client_for(Role.MANAGEMENT, "mgr@example.com")
    assert "This time:" not in c.get(f"/duties/{job.id}").text
    assert c.get(f"/duties/occurrence-files/{row.id}").status_code == 403
    assert c.post_form(f"/duties/{job.id}/runway/done", {"due": "2027-12-15"}).status_code == 403


def test_a_step_page_shows_the_whole_job(client_for, db, job):
    c = client_for(Role.BOARD, "board@example.com")
    send = _step(job, "Send draft to owners")
    page = c.get(f"/duties/{send.id}").text
    assert "This time: Budget, due Dec 15, 2027" in page and "Draft budget" in page
    assert db.get(Duty, send.id).parent_id == job.id
