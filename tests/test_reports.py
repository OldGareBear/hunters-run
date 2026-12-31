"""Reports an automation keeps, and their findings: made from what code found, decided by
the report's owner and editors (todo, duty, reject, reword, raise anyway, undo), carried
forward to the next report, and the same from the page and the MCP tools."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import (
    AuditLog,
    Automation,
    AutomationRun,
    Duty,
    DutyInstance,
    Finding,
    Report,
)
from app.permissions import Role
from app.services import automation_reads as reads
from app.services import findings as finding_service
from app.services import offices
from app.services import reports as report_service
from app.services import scheduled_automations as sched
from app.services.duties import local_today
from app.usecases import reports as cases
from app.usecases.base import Actor, NotAllowed, NotFound, UseCaseError
from tests.test_duty_tools import _mcp, _names, _token

TODAY = local_today()


def _flag(fid, level="now", title="", detail="", explanation=None):
    f = {"id": fid, "level": level, "title": title or fid, "detail": detail}
    if explanation:
        f["explanation"] = explanation
    return f


OCTOBER = [
    _flag("over-Insurance", "now", "Insurance is $4,210.00 over its budget for the year"),
    _flag("norec-Reserve", "ask", "No bank reconciliation for Reserve", "Book balance only."),
    _flag(
        "over-Accounting",
        "now",
        "Accounting is $900.00 over budget",
        explanation={"status": "explained", "reason": "the audit cost more", "source": "minutes"},
    ),  # fmt: skip
    _flag("transfer-unseen-2026-10-15", "ask", "A transfer of $8,333.00 isn't at the bank"),
]


@pytest.fixture
def treasurer(db, make_user):
    offices.offices(db)
    user = make_user(Role.BOARD, "treasurer@example.com", "Terry Treasurer")
    user.offices = ["treasurer"]
    db.commit()
    return user


@pytest.fixture
def other(make_user):
    return make_user(Role.BOARD, "other@example.com", "Other Board")


def _automation(db, **kw) -> Automation:
    row = Automation(
        name="Monthly finance review", action="scheduled", trigger="schedule", status="on",
        schedule={"every": "report", "report": "financial"}, reads=["budget_check"],
        does=["email", sched.KEEP_REPORT], recipients=["office:treasurer"],
        ask="Say how we're doing.", **kw,
    )  # fmt: skip
    db.add(row)
    db.commit()
    return row


def _keep(db, auto, flags, key="report:financial:2026-10-31", context="October 2026"):
    run = db.scalar(
        select(AutomationRun).where(AutomationRun.automation_id == auto.id,
                                    AutomationRun.message_key == key)
    ) or AutomationRun(automation_id=auto.id, message_key=key, status="checking")  # fmt: skip
    db.add(run)
    db.flush()
    reading = reads.Reading(
        Role.BOARD, [reads.Source("r1", "budget_check", "Budget", "", findings=flags)]
    )
    report = report_service.keep_for_run(db, auto, run, reading, context)
    db.commit()
    return report


def _by_key(report):
    return {f.key: f for f in report.findings}


# --- Making a report ---------------------------------------------------------------------


def test_a_report_belongs_to_the_office_it_emails_and_holds_code_s_findings(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    assert report.owner == "office:treasurer" and report.editors == []
    assert report.title == "Monthly finance review: October 2026"
    found = _by_key(report)
    assert set(found) == {"over-Insurance", "norec-Reserve", "over-Accounting", "transfer-unseen"}
    assert found["over-Insurance"].state == "open" and found["over-Insurance"].amount == 4210.0
    assert found["over-Accounting"].state == "explained"
    assert found["norec-Reserve"].level == "ask"


def test_running_again_refreshes_the_words_and_keeps_the_decisions(db, treasurer):
    auto = _automation(db)
    report = _keep(db, auto, OCTOBER)
    finding_service.reject(db, _by_key(report)["norec-Reserve"], treasurer, "not_worth")
    db.commit()
    again = _keep(db, auto, [_flag("norec-Reserve", "ask", "Still no reconciliation")])
    assert again.id == report.id
    kept = _by_key(again)["norec-Reserve"]
    assert kept.state == "rejected" and kept.title == "Still no reconciliation"


def test_an_automation_for_management_alone_keeps_no_report(db, treasurer):
    auto = _automation(
        db,
    )
    auto.recipients = ["management"]
    db.commit()
    assert _keep(db, auto, OCTOBER) is None


def test_keys_lose_their_dates_and_amounts_come_from_the_words():
    assert finding_service.key_of("reserve-out-2026-09-30") == "reserve-out"
    assert finding_service.key_of("dup-Acme-412.5") == "dup-Acme-412.5"
    assert finding_service.amount_of("It went to -$13,925.28 at the bank") == 13925.28
    assert finding_service.amount_of("No reconciliation") is None


def test_the_card_says_it_keeps_a_report_only_when_it_reads_what_raises_findings(db, treasurer):
    card = sched.check_card(
        {"schedule": {"every": "week"}, "reads": ["calendar_todos"],
         "does": ["email", "keep_report"], "to": ["board"], "name": "Weekly",
         "ask": "List what's due."},
        "Every week, email the board what's due.",
    )  # fmt: skip
    assert card.does == ("email",)
    auto = _automation(db)
    assert "keeps a report of its findings for the Treasurer" in sched.describe(auto)["does"]


# --- The next report ---------------------------------------------------------------------


def test_the_next_report_carries_forward_what_became_of_each_finding(db, treasurer):
    auto = _automation(db)
    october = _keep(db, auto, OCTOBER)
    found = _by_key(october)
    todo = finding_service.make_duty(
        db, found["norec-Reserve"], treasurer,
        finding_service.TodoFields("Ask for the reserve reconciliation", "", "management", TODAY),
    )  # fmt: skip
    finding_service.reject(db, found["over-Insurance"], treasurer, "explained", "Paid early.")
    db.commit()
    november = _keep(
        db, auto,
        [_flag("norec-Reserve", "ask", "No bank reconciliation for Reserve"),
         _flag("over-Insurance", "now", "Insurance is $5,000.00 over")],
        key="report:financial:2026-11-30", context="November 2026",
    )  # fmt: skip
    nov = _by_key(november)
    assert nov["norec-Reserve"].state == "todo" and nov["norec-Reserve"].duty_id == todo.id
    assert "Still open" in nov["norec-Reserve"].history
    # Rejected as explained, and grown by less than a quarter: it stays quiet.
    assert nov["over-Insurance"].state == "rejected" and nov["over-Insurance"].held
    assert "Settled in Monthly finance review: October 2026" in nov["over-Insurance"].history
    assert "Paid early." in nov["over-Insurance"].history
    # October's findings that November didn't raise, and nobody decided, are resolved.
    db.refresh(october)
    old = _by_key(october)
    assert old["over-Accounting"].state == "resolved" and old["transfer-unseen"].state == "resolved"
    assert old["norec-Reserve"].state == "todo"


def test_a_todo_marked_done_that_didn_t_fix_it_is_raised_again_saying_so(db, treasurer):
    auto = _automation(db)
    found = _by_key(_keep(db, auto, OCTOBER))
    duty = finding_service.make_duty(
        db, found["norec-Reserve"], treasurer,
        finding_service.TodoFields("Get the reserve reconciliation", "", "board", TODAY),
    )  # fmt: skip
    db.add(DutyInstance(duty_id=duty.id, due=TODAY, completed_by_id=treasurer.id))
    db.commit()
    nov = _by_key(_keep(db, auto, OCTOBER[1:2], key="report:financial:2026-11-30",
                        context="November 2026"))  # fmt: skip
    assert nov["norec-Reserve"].state == "open" and nov["norec-Reserve"].duty_id is None
    assert "was marked done" in nov["norec-Reserve"].history


# --- Deciding ------------------------------------------------------------------------------


def test_a_todo_starts_from_the_finding_and_is_the_report_owner_s(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    f = _by_key(report)["norec-Reserve"]
    actor = Actor(treasurer)
    done = cases.decide(db, actor, f.id, cases.TODO)
    duty = db.get(Duty, db.get(Finding, f.id).duty_id)
    # Even a question for management stays the owner's: they answer for the report.
    assert duty.title == "No bank reconciliation for Reserve"
    assert duty.owners == ["office:treasurer"]
    assert duty.repeat == "none" and duty.first_due == TODAY + timedelta(days=14)
    assert "Book balance only." in duty.details and report.title in duty.details
    assert done.message.startswith('Added the todo "No bank reconciliation for Reserve"')
    assert db.scalar(select(AuditLog).where(AuditLog.action == "finding.todo")) is not None
    view = cases.get_report(db, actor, report.id)
    shown = next(v for v in view.findings if v.id == f.id)
    assert shown.state_words == "Todo" and shown.duty_owner == "Treasurer"
    assert shown.status.startswith("Todo for Treasurer, due")
    assert shown.choices == (cases.CONTEXT, cases.EDIT, cases.UNDO)
    # Undecided findings come first; the decided one goes to the end.
    assert view.findings[-1].id == f.id and view.decided == 1
    turns = view.turns
    assert [t.kind for t in turns] == ["todo"] and turns[0].newest


def test_a_duty_repeats_and_an_owner_must_be_one_the_calendar_knows(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    f = _by_key(report)["over-Insurance"]
    actor = Actor(treasurer)
    with pytest.raises(UseCaseError):
        cases.decide(db, actor, f.id, cases.DUTY, owner="someone@outside.example")
    cases.decide(
        db, actor, f.id, cases.DUTY, title="Watch insurance each month", owner="office:treasurer"
    )
    duty = db.get(Duty, db.get(Finding, f.id).duty_id)
    assert duty.repeat == "monthly" and duty.owners == ["office:treasurer"]
    assert db.get(Finding, f.id).state == "duty"


def test_a_rejection_note_can_t_name_an_owner(db, treasurer, make_user):
    make_user(Role.HOMEOWNER, "pat@home.example", "Pat Whitcombe")
    report = _keep(db, _automation(db), OCTOBER)
    f = _by_key(report)["over-Insurance"]
    actor = Actor(treasurer)
    with pytest.raises(UseCaseError, match="owners' names"):
        cases.decide(db, actor, f.id, cases.REJECT, reason="explained", note="Whitcombe paid late.")
    with pytest.raises(UseCaseError, match="Pick why"):
        cases.decide(db, actor, f.id, cases.REJECT, reason="because")
    cases.decide(db, actor, f.id, cases.REJECT, reason="explained", note="An owner paid late.")
    row = db.get(Finding, f.id)
    assert row.state == "rejected" and row.note == "An owner paid late."
    assert row.decided_by_id == treasurer.id


def test_rewording_keeps_code_s_words(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    found = _by_key(report)
    actor = Actor(treasurer)
    cases.decide(db, actor, found["over-Insurance"].id, cases.EDIT, title="Insurance ran over",
                 details="Renewal came in high.")  # fmt: skip
    row = db.get(Finding, found["over-Insurance"].id)
    assert finding_service.shown_title(row) == "Insurance ran over"
    assert row.title.startswith("Insurance is $4,210.00") and row.state == "open"
    # An explained finding is decided like any other: there's no separate "raise it".
    view = cases.get_report(db, actor, report.id)
    explained = next(v for v in view.findings if v.id == found["over-Accounting"].id)
    assert explained.undecided and cases.TODO in explained.choices


def test_undo_takes_a_todo_off_the_calendar_unless_it_s_done(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    found = _by_key(report)
    actor = Actor(treasurer)
    cases.decide(db, actor, found["norec-Reserve"].id, cases.TODO)
    duty_id = db.get(Finding, found["norec-Reserve"].id).duty_id
    cases.decide(db, actor, found["norec-Reserve"].id, cases.UNDO)
    assert db.get(Duty, duty_id) is None
    assert db.get(Finding, found["norec-Reserve"].id).state == "open"
    cases.decide(db, actor, found["over-Insurance"].id, cases.TODO)
    duty_id = db.get(Finding, found["over-Insurance"].id).duty_id
    db.add(DutyInstance(duty_id=duty_id, due=TODAY, completed_by_id=treasurer.id))
    db.commit()
    with pytest.raises(UseCaseError, match="marked done"):
        cases.decide(db, actor, found["over-Insurance"].id, cases.UNDO)


# --- Who sees it ---------------------------------------------------------------------------


def test_only_its_owner_and_editors_open_it_and_the_owner_picks_the_editors(
    db, treasurer, other, make_user
):
    report = _keep(db, _automation(db), OCTOBER)
    f = _by_key(report)["over-Insurance"]
    with pytest.raises(NotFound):
        cases.get_report(db, Actor(other), report.id)
    with pytest.raises(NotFound):
        cases.decide(db, Actor(other), f.id, cases.TODO)
    assert cases.list_reports(db, Actor(other)) == []
    pm = make_user(Role.MANAGEMENT, "pm@manager.example")
    homeowner = make_user(Role.HOMEOWNER, "o@home.example")
    with pytest.raises(NotAllowed):
        cases.list_reports(db, Actor(homeowner))
    # Management can't be let in: what the finance review reads is the board's.
    choices = [g for g, _ in cases.get_report(db, Actor(treasurer), report.id).editor_choices]
    assert "board" in choices and "management" not in choices
    with pytest.raises(UseCaseError):
        cases.set_editors(db, Actor(treasurer), report.id, ["management"])
    cases.set_editors(db, Actor(treasurer), report.id, ["board"])
    assert cases.get_report(db, Actor(other), report.id).id == report.id
    with pytest.raises(NotAllowed):
        cases.set_editors(db, Actor(other), report.id, [])
    with pytest.raises(NotFound):
        cases.get_report(db, Actor(pm), report.id)
    # Whoever holds the office now owns it: a new treasurer, the old one no longer.
    treasurer.offices = []
    other.offices = ["treasurer"]
    db.commit()
    assert report_service.is_owner(other, report) and not report_service.is_owner(treasurer, report)


# --- The page, the email and the tools -------------------------------------------------------


def test_the_page_shows_the_findings_and_decides_them(db, treasurer, other, client_for, client):
    report = _keep(db, _automation(db), OCTOBER)
    f = _by_key(report)["norec-Reserve"]
    client.login(treasurer.email)
    page = client.get(f"/reports/{report.id}")
    assert page.status_code == 200
    assert "No bank reconciliation for Reserve" in page.text and "Talk it through" in page.text
    assert "For management" not in page.text and "Still raise it" not in page.text
    assert page.headers["Permissions-Policy"].startswith("camera=(), microphone=(self)")
    assert "the audit cost more" in page.text
    resp = client.post_form(
        f"/reports/{report.id}/findings/{f.id}",
        {"action": "todo", "title": "Ask for the reconciliation", "details": "",
         "owner": "management", "due": (TODAY + timedelta(days=7)).isoformat()},
    )  # fmt: skip
    assert resp.status_code == 303
    db.expire_all()
    duty = db.get(Duty, db.get(Finding, f.id).duty_id)
    assert duty.title == "Ask for the reconciliation" and duty.first_due == TODAY + timedelta(
        days=7
    )
    assert client.get("/reports").status_code == 200
    stranger = client_for(Role.BOARD, "stranger@example.com")
    assert stranger.get(f"/reports/{report.id}").status_code == 404


def test_the_finance_review_email_links_its_report_for_the_treasurer(db, treasurer, monkeypatch):
    auto = _automation(db)
    report = _keep(db, auto, OCTOBER)
    run = db.get(AutomationRun, report.run_id)
    run.facts = ["Insurance is over its budget."]
    run.automation = auto
    sched.deliver(db, run)
    db.commit()
    from app.models import EmailMessage

    mail = db.scalar(select(EmailMessage).where(EmailMessage.kind == "automation_message"))
    assert f"/reports/{report.id}" in mail.text_body
    assert mail.to_email == "treasurer@example.com"
    assert get_settings().base_url.rstrip("/") in mail.text_body


def test_the_tools_list_a_report_and_decide_a_finding(client, db, treasurer, other):
    report = _keep(db, _automation(db), OCTOBER)
    f = _by_key(report)["over-Insurance"]
    read = _token(db, treasurer, "read")
    assert {"list_reports", "get_report"} <= _names(client, read)
    assert "decide_finding" not in _names(client, read)
    token = _token(db, treasurer, "read write")
    listed = _mcp(client, token, "tools/call", {"name": "list_reports", "arguments": {}})
    assert listed["result"]["structuredContent"]["reports"][0]["id"] == report.id
    got = _mcp(client, token, "tools/call", {"name": "get_report", "arguments": {}})
    shown = got["result"]["structuredContent"]["findings"]
    assert {f["id"] for f in shown} == {f.id for f in report.findings if not f.held}
    answer = _mcp(
        client, token, "tools/call",
        {"name": "decide_finding",
         "arguments": {"finding_id": f.id, "action": "reject", "reason": "not_worth"}},
    )  # fmt: skip
    assert answer["result"]["structuredContent"]["message"].startswith("Taken out.")
    db.expire_all()
    assert db.get(Finding, f.id).state == "rejected"
    outsider = _token(db, other, "read write")
    refused = _mcp(
        client, outsider, "tools/call",
        {"name": "decide_finding", "arguments": {"finding_id": f.id, "action": "undo"}},
    )  # fmt: skip
    assert refused["result"]["isError"] is True


def test_reports_and_findings_stay_in_their_community(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    assert db.scalar(select(Report)).community_id == report.community_id
    assert {f.community_id for f in report.findings} == {report.community_id}


# --- Rejections that hold, and notes that teach -------------------------------------------

NOV = "report:financial:2026-11-30"


def _reject(db, f, user, reason="not_worth", note="", until=None):
    finding_service.reject(db, f, user, reason, note, until)
    db.commit()


def test_a_rejected_finding_stays_quiet_next_month_unless_it_gets_worse(db, treasurer):
    auto = _automation(db)
    found = _by_key(_keep(db, auto, OCTOBER))
    _reject(db, found["over-Insurance"], treasurer, "explained", "Paid the renewal early.")
    _reject(db, found["norec-Reserve"], treasurer)
    _reject(db, found["transfer-unseen"], treasurer)
    november = _keep(
        db, auto,
        [_flag("over-Insurance", "now", "Insurance is $5,000.00 over its budget"),  # +19%
         _flag("norec-Reserve", "now", "No bank reconciliation for Reserve"),  # ask -> now
         _flag("transfer-unseen-2026-11-12", "ask", "A transfer of $20,000.00 isn't at the bank")],
        key=NOV, context="November 2026",
    )  # fmt: skip
    nov = _by_key(november)
    held = nov["over-Insurance"]
    assert held.state == "rejected" and held.held and held.note == "Paid the renewal early."
    assert held.rejected_amount == 4210.0 and "Settled in" in held.history
    assert nov["norec-Reserve"].state == "open"
    assert "now reads as needs you" in nov["norec-Reserve"].history
    assert nov["transfer-unseen"].state == "open"
    assert "grown from $8,333.00 to $20,000.00" in nov["transfer-unseen"].history
    view = cases.get_report(db, Actor(treasurer), november.id)
    assert [v.id for v in view.settled] == [held.id]
    assert all(v.id != held.id for v in view.findings)


def test_a_rejection_runs_out_and_retiring_it_ends_it_now(db, treasurer):
    auto = _automation(db)
    found = _by_key(_keep(db, auto, OCTOBER))
    with pytest.raises(finding_service.FindingError):
        _reject(db, found["over-Insurance"], treasurer, until=TODAY)
    _reject(db, found["over-Insurance"], treasurer, until=TODAY + timedelta(days=1))
    assert found["over-Insurance"].hold_until == TODAY + timedelta(days=1)
    actor = Actor(treasurer)
    cases.decide(db, actor, found["over-Insurance"].id, cases.RETIRE)
    nov = _by_key(_keep(db, auto, OCTOBER, key=NOV, context="November 2026"))
    assert nov["over-Insurance"].state == "open" and "ran out" in nov["over-Insurance"].history


def test_what_the_board_settled_reads_as_fyi_to_the_automation(db, treasurer):
    from app.services.finances import sources

    auto = _automation(db)
    found = _by_key(_keep(db, auto, OCTOBER))
    _reject(db, found["over-Insurance"], treasurer, "explained", "Paid the renewal early.")
    flags = sources.with_settled(OCTOBER, finding_service.settled(db, OCTOBER))
    ins = next(f for f in flags if f["id"] == "over-Insurance")
    assert ins["level"] == "info" and ins["settled"] == "Already explained: Paid the renewal early."
    assert "Don't raise it" in sources._findings_text([ins])
    bigger = [_flag("over-Insurance", "now", "Insurance is $9,000.00 over its budget")]
    assert finding_service.settled(db, bigger) == {}


def test_notes_in_force_are_capped_and_listed_with_what_was_called_wrong(
    db, treasurer, monkeypatch, client
):
    auto = _automation(db)
    found = _by_key(_keep(db, auto, OCTOBER))
    monkeypatch.setattr(finding_service, "MAX_NOTES", 1)
    _reject(db, found["over-Insurance"], treasurer, "explained", "Paid early.")
    with pytest.raises(finding_service.FindingError, match="already has 1 notes"):
        _reject(db, found["norec-Reserve"], treasurer, "explained", "Management said so.")
    _reject(db, found["transfer-unseen"], treasurer, "wrong", "That's the petty cash top-up.")
    views = cases.board_notes(db, Actor(treasurer))
    assert [n.note for n in views[0].notes] == ["Paid early."]
    assert [n.note for n in views[0].wrong] == ["That's the petty cash top-up."]
    client.login(treasurer.email)
    page = client.get("/reports/notes")
    assert page.status_code == 200 and "Paid early." in page.text and "petty cash" in page.text
    resp = client.post_form(
        f"/reports/{found['over-Insurance'].report_id}/findings/{found['over-Insurance'].id}",
        {"action": "retire", "back_to": "notes"},
    )
    assert resp.status_code == 303 and resp.headers["location"].startswith("/reports/notes")
    db.expire_all()
    assert cases.board_notes(db, Actor(treasurer))[0].notes == ()


def test_the_explanation_step_reads_the_board_s_note_first_and_checks_it(db, treasurer):
    from app.services import explanations
    from app.services.finances import calculate

    auto = _automation(db)
    found = _by_key(_keep(db, auto, OCTOBER))
    _reject(
        db, found["over-Insurance"], treasurer, "explained", "The insurance renewal was paid early."
    )
    notes = calculate._board_notes(db, OCTOBER)
    assert list(notes) == ["over-Insurance"]
    assert notes["over-Insurance"][0].title.startswith("The board's note on Monthly finance")

    class Model:
        prompts = []

        def ask(self, *, model, system, prompt, schema, max_tokens, **how):
            self.prompts.append(prompt)
            key = prompt.split('<passage key="')[1].split('"')[0]
            return type("R", (), {"data": {"results": [
                {"finding": "over-Insurance", "status": "explained", "passage": key,
                 "quote": "The insurance renewal was paid early.", "reason": "paid early"},
            ]}})()  # fmt: skip

    model = Model()
    finding = explanations.Finding("over-Insurance", "Insurance is over its budget")
    found_now, _ = explanations.explain(
        db, Role.BOARD, [finding], model, "m", now=datetime.now(UTC), notes=notes
    )
    assert "The insurance renewal was paid early." in model.prompts[0]
    assert found_now["over-Insurance"]["status"] == "explained"
    assert found_now["over-Insurance"]["source"].startswith("The board's note")


# --- Publishing and sharing ---------------------------------------------------------------


def test_the_draft_is_written_from_the_findings_as_the_editors_left_them(db, treasurer):
    from app.services import report_publishing as publishing

    auto = _automation(db)
    report = _keep(db, auto, OCTOBER)
    found = _by_key(report)
    actor = Actor(treasurer)
    cases.decide(db, actor, found["norec-Reserve"].id, cases.TODO,
                 title="Ask for the reserve reconciliation")  # fmt: skip
    cases.decide(db, actor, found["transfer-unseen"].id, cases.REJECT, reason="not_worth")
    cases.update_draft(db, actor, report.id, owner_note="A quiet month.", refresh=True)
    text = db.get(Report, report.id).draft
    assert "## What needs the board now\n- Insurance is $4,210.00 over its budget" in text
    assert "## What's being done\n- Ask for the reserve reconciliation: for Treasurer, due" in text
    assert "## Worth knowing\n- Accounting is $900.00 over budget: the audit cost more." in text
    assert "## A note from the Treasurer\nA quiet month." in text
    assert "transfer" not in text.lower()  # rejected: left out, and nothing says so
    # Hand edits stay until someone refreshes on purpose.
    cases.update_draft(db, actor, report.id, text="My own words.")
    with pytest.raises(UseCaseError, match="changed by hand"):
        cases.update_draft(db, actor, report.id, refresh=True)
    cases.update_draft(db, actor, report.id, refresh=True, force=True)
    assert db.get(Report, report.id).draft.startswith("Monthly finance review")
    assert publishing.build_draft(db, db.get(Report, report.id)) == db.get(Report, report.id).draft


def test_publishing_keeps_a_version_sends_nothing_and_marks_the_reminder_done(db, treasurer, other):
    from app.models import EmailMessage

    report = _keep(db, _automation(db), OCTOBER)
    duty = db.get(Duty, report.publish_duty_id)
    assert duty.title == "Publish Monthly finance review: October 2026"
    assert duty.owners == ["office:treasurer"] and duty.first_due == TODAY + timedelta(days=7)
    actor = Actor(treasurer)
    with pytest.raises(NotFound):
        cases.publish(db, Actor(other), report.id)
    done = cases.publish(db, actor, report.id)
    assert "Nothing was sent" in done.message
    assert db.scalar(select(EmailMessage)) is None
    assert db.scalar(select(DutyInstance).where(DutyInstance.duty_id == duty.id)) is not None
    with pytest.raises(UseCaseError, match="Nothing has changed"):
        cases.publish(db, actor, report.id)
    # Editors only, until the owner says otherwise.
    with pytest.raises(NotFound):
        cases.get_published(db, Actor(other), report.id)
    cases.set_visibility(db, actor, report.id, "board")
    assert cases.get_published(db, Actor(other), report.id).number == 1
    with pytest.raises(UseCaseError):
        cases.set_visibility(db, actor, report.id, "board_management")  # board-only reads
    # A decision after publishing makes version 2, with what changed.
    f = _by_key(db.get(Report, report.id))["over-Insurance"]
    cases.decide(db, actor, f.id, cases.TODO)
    cases.update_draft(db, actor, report.id, refresh=True)
    cases.publish(db, actor, report.id)
    view = cases.get_report(db, actor, report.id)
    assert [v.number for v in view.versions] == [2, 1]
    assert view.versions[0].changes == ("Insurance is $4,210.00 over its budget for the year: "
                                        "now made a todo.",)  # fmt: skip


def test_sharing_emails_a_group_on_the_portal_whole_then_what_changed(
    db, treasurer, other, make_user
):
    from app.models import EmailMessage

    make_user(Role.MANAGEMENT, "pm@manager.example")
    report = _keep(db, _automation(db), OCTOBER)
    actor = Actor(treasurer)
    with pytest.raises(UseCaseError, match="Publish a version first"):
        cases.share(db, actor, report.id, "board")
    cases.publish(db, actor, report.id)
    with pytest.raises(UseCaseError, match="Pick a group"):
        cases.share(db, actor, report.id, "management")  # it reads the board's finances
    with pytest.raises(UseCaseError, match="Pick a group"):
        cases.share(db, actor, report.id, "someone@outside.example")
    done = cases.share(db, actor, report.id, "board")
    assert done.message == "Emailed version 1 to All board members (2)."
    mail = db.scalar(select(EmailMessage).where(EmailMessage.kind == "report_share"))
    assert set(mail.to_email.split(", ")) == {"treasurer@example.com", "other@example.com"}
    assert mail.subject.endswith(": Monthly finance review: October 2026")
    assert "## What needs the board" in mail.text_body
    assert f"/reports/{report.id}" not in mail.text_body  # the board can't open it yet
    cases.set_visibility(db, actor, report.id, "board")
    f = _by_key(db.get(Report, report.id))["over-Insurance"]
    cases.decide(db, actor, f.id, cases.REJECT, reason="not_worth")
    cases.update_draft(db, actor, report.id, refresh=True)
    cases.publish(db, actor, report.id)
    cases.share(db, actor, report.id, "board")
    second = db.scalars(
        select(EmailMessage).where(EmailMessage.kind == "report_share").order_by(EmailMessage.id)
    ).all()[-1]
    assert second.subject.endswith("(version 2)")
    assert "now set aside" in second.text_body and "## What needs the board" not in second.text_body
    assert f"/reports/{report.id}" in second.text_body
    assert cases.get_report(db, actor, report.id).versions[0].shared_with == ("All board members",)


def test_a_reader_sees_only_the_published_version_on_the_page(db, treasurer, other, client):
    report = _keep(db, _automation(db), OCTOBER)
    actor = Actor(treasurer)
    cases.publish(db, actor, report.id)
    cases.set_visibility(db, actor, report.id, "board")
    client.login(other.email)
    page = client.get(f"/reports/{report.id}")
    assert page.status_code == 200 and "Version 1, published" in page.text
    assert "Make it a todo" not in page.text
    assert any(r.id == report.id and not r.may_edit for r in cases.list_reports(db, Actor(other)))


def test_the_owner_publishes_and_shares_from_the_page_and_the_tools(db, treasurer, client):
    report = _keep(db, _automation(db), OCTOBER)
    client.login(treasurer.email)
    page = client.get(f"/reports/{report.id}")
    assert "The report as the board will read it" in page.text and ">Publish<" in page.text
    assert client.post_form(f"/reports/{report.id}/publish").status_code == 303
    assert (
        client.post_form(f"/reports/{report.id}/visibility", {"visibility": "board"}).status_code
        == 303
    )
    db.expire_all()
    assert db.get(Report, report.id).visibility == "board"
    token = _token(db, treasurer, "read write")
    call = {"name": "share_report", "arguments": {"report_id": report.id, "group": "board"}}
    answer = _mcp(client, token, "tools/call", call)
    assert answer["result"]["structuredContent"]["message"].startswith("Emailed version 1")


# --- Talking a report through ------------------------------------------------------------


class _Writer:
    """A stand-in for the model: answers with the write-up it's handed, and records
    what it was asked."""

    def __init__(self, text="A short report.", reply="Done.", take_out=(), context=()):
        self.text, self.reply = text, reply
        self.take_out, self.context = list(take_out), list(context)
        self.prompts: list[str] = []

    def ask(self, *, model, system, prompt, schema, max_tokens=None, **how):
        from app.services.weekly_review import ModelReply

        self.prompts.append(prompt)
        data = {
            "text": self.text, "reply": self.reply,
            "take_out": [{"finding": f, "text": t} for f, t in self.take_out],
            "context": [{"finding": f, "text": t} for f, t in self.context],
        }  # fmt: skip
        return ModelReply(data, model="test", input_tokens=10, output_tokens=10)


def test_saying_what_s_wrong_rewrites_the_report_and_settles_the_finding(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    found = _by_key(report)
    ins, rec = found["over-Insurance"], found["norec-Reserve"]
    actor = Actor(treasurer)
    writer = _Writer(
        text="Spending was on plan. Insurance only looks high: the renewal was paid early.",
        reply="I took the insurance finding out and said why.",
        take_out=[(f"F{ins.id}", "The renewal was paid early, in September.")],
        context=[(f"F{rec.id}", "Management is resending the statement.")],
    )
    done = cases.say(db, actor, report.id, "Insurance isn't over, we prepaid it.", model=writer)
    assert done.message == "I took the insurance finding out and said why."
    assert "Insurance isn't over" in writer.prompts[0] and f"[F{ins.id}]" in writer.prompts[0]
    db.expire_all()
    ins_row, rec_row = db.get(Finding, ins.id), db.get(Finding, rec.id)
    assert ins_row.state == "rejected" and ins_row.reject_reason == "explained"
    assert ins_row.note == "The renewal was paid early, in September."
    assert rec_row.context == "Management is resending the statement." and rec_row.state == "open"
    view = cases.get_report(db, actor, report.id)
    assert view.blocks[0][0].startswith("Spending was on plan") and view.blocks[0][1]
    assert not view.behind
    turn = view.turns[-1]
    assert turn.kind == "say" and turn.ask_remember and turn.newest
    # The next review reads what was said, unless it's kept to this report.
    notes = finding_service.notes_by_key(db)
    assert {n.text for n in notes["norec-Reserve"]} == {"Management is resending the statement."}
    cases.remember_turn(db, actor, report.id, turn.id, False)
    db.expire_all()
    assert "norec-Reserve" not in finding_service.notes_by_key(db)
    assert db.get(Finding, ins.id).remember is False
    # Undo puts the findings and the words back as they were.
    cases.undo_turn(db, actor, report.id)
    db.expire_all()
    assert db.get(Finding, ins.id).state == "open" and db.get(Finding, rec.id).context == ""
    view = cases.get_report(db, actor, report.id)
    assert view.turns[-1].undone and not any(changed for _, changed in view.blocks)
    with pytest.raises(UseCaseError, match="nothing to undo"):
        cases.undo_turn(db, actor, report.id)


def test_a_rewrite_that_changes_a_figure_is_refused(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    actor = Actor(treasurer)
    writer = _Writer(text="Insurance is $9,999.00 over budget.")
    with pytest.raises(UseCaseError, match="changed a figure"):
        cases.say(db, actor, report.id, "Make it shorter.", model=writer)
    assert db.get(Report, report.id).turns == []
    # A figure the editor gave is fine.
    writer = _Writer(text="Insurance is $4,210.00 over; $1,200.00 of it is the renewal.")
    cases.say(db, actor, report.id, "Say $1,200.00 of it is the renewal.", model=writer)
    assert "$1,200.00" in db.get(Report, report.id).draft


def test_what_s_said_can_t_name_an_owner(db, treasurer, make_user):
    make_user(Role.HOMEOWNER, "pat@home.example", "Pat Whitcombe")
    report = _keep(db, _automation(db), OCTOBER)
    with pytest.raises(UseCaseError, match="owners' names"):
        cases.say(db, Actor(treasurer), report.id, "Whitcombe paid late.", model=_Writer())


def test_a_remembered_way_of_writing_carries_to_next_month(db, treasurer):
    auto = _automation(db)
    oct_ = _keep(db, auto, OCTOBER)
    actor = Actor(treasurer)
    cases.say(db, actor, oct_.id, "Keep it to five sentences.", model=_Writer())
    turn = db.get(Report, oct_.id).turns[-1]
    cases.remember_turn(db, actor, oct_.id, turn.id, True)
    nov = _keep(db, auto, OCTOBER[:1], key="report:financial:2026-11-30", context="November 2026")
    writer = _Writer()
    cases.rewrite(db, actor, nov.id, model=writer)
    assert "Keep it to five sentences." in writer.prompts[0]


def test_context_from_the_button_and_publishing_writes_it_in(db, treasurer):
    report = _keep(db, _automation(db), OCTOBER)
    f = _by_key(report)["norec-Reserve"]
    actor = Actor(treasurer)
    cases.decide(db, actor, f.id, cases.CONTEXT, context="The bank changed its email.",
                 remember=False)  # fmt: skip
    row = db.get(Finding, f.id)
    assert row.context == "The bank changed its email." and row.remember is False
    view = cases.get_report(db, actor, report.id)
    assert view.behind and view.turns[-1].kind == "context"
    writer = _Writer(text="The reserve statement is late; the bank changed its email.")
    from app.services import report_publishing as publishing

    publishing.publish(db, db.get(Report, report.id), treasurer, model=writer)
    assert "The bank changed its email." in writer.prompts[0]
    assert db.get(Report, report.id).versions[-1].text.startswith("The reserve statement")


def test_kept_to_this_report_a_rejection_lets_next_month_raise_it(db, treasurer):
    auto = _automation(db)
    oct_ = _keep(db, auto, OCTOBER)
    f = _by_key(oct_)["over-Insurance"]
    cases.decide(db, Actor(treasurer), f.id, cases.REJECT, reason="not_worth",
                 remember=False)  # fmt: skip
    assert db.get(Finding, f.id).hold_until == local_today() - timedelta(days=1)
    nov = _by_key(_keep(db, auto, OCTOBER[:1], key="report:financial:2026-11-30",
                        context="November 2026"))  # fmt: skip
    assert nov["over-Insurance"].held is False


# --- One report per occurrence -------------------------------------------------------------


def test_a_run_again_for_the_same_month_refreshes_the_one_report(db, treasurer):
    """Run now, or the month before arriving late, runs October again under another key:
    it's still October's report, and what's no longer raised resolves."""
    auto = _automation(db)
    first = _keep(db, auto, OCTOBER)
    again = _keep(db, auto, [_flag("norec-Reserve", "ask", "Still no reconciliation")],
                  key="manual:2026-12-24T15:49:00+00:00")  # fmt: skip
    late = _keep(db, auto, [_flag("norec-Reserve", "ask", "Still no reconciliation")],
                 key="report:financial:2026-10-31+2026-09-30")  # fmt: skip
    assert first.id == again.id == late.id
    assert len(db.scalars(select(Report)).all()) == 1
    found = _by_key(late)
    assert found["norec-Reserve"].state == "open"
    assert found["over-Insurance"].state == "resolved"
    assert "run again" in found["over-Insurance"].history
    assert first.publish_duty_id is not None


def test_a_finding_a_run_missed_reopens_when_a_later_run_raises_it_again(db, treasurer):
    """A run that misses findings (say, the budget couldn't be read) resolves them; the
    next run that raises them again opens them again, so they aren't lost."""
    auto = _automation(db)
    _keep(db, auto, OCTOBER)
    _keep(db, auto, [_flag("norec-Reserve", "ask", "Still no reconciliation")],
          key="manual:2026-12-24T15:49:00+00:00")  # fmt: skip
    back = _by_key(_keep(db, auto, OCTOBER, key="manual:2026-12-24T16:30:00+00:00"))
    assert back["over-Insurance"].state == "open" and not back["over-Insurance"].history


def test_last_month_s_finding_a_missed_run_resolved_reopens_too(db, treasurer):
    auto = _automation(db)
    oct_ = _keep(db, auto, OCTOBER)
    nov_key, ctx = "report:financial:2026-11-30", "November 2026"
    _keep(db, auto, [_flag("norec-Reserve", "ask", "x")], key=nov_key, context=ctx)
    assert _by_key(oct_)["over-Insurance"].state == "resolved"
    _keep(db, auto, OCTOBER, key="manual:2026-12-28T21:00:00+00:00", context=ctx)
    db.refresh(oct_)
    assert _by_key(oct_)["over-Insurance"].state == "open"


def test_a_replaced_report_opens_the_one_that_took_its_place(db, treasurer, client_for):
    auto = _automation(db)
    old = _keep(db, auto, OCTOBER, key="report:financial:2026-10-31", context="")
    new = _keep(db, auto, OCTOBER, key="manual:2026-12-24T15:49:00+00:00", context="")
    old.replaced_by_id = new.id
    db.commit()
    assert [r.id for r in report_service.visible_to(db, treasurer)] == [new.id]
    c = client_for(Role.BOARD, "b9@example.com")
    resp = c.get(f"/reports/{old.id}", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == f"/reports/{new.id}"


def test_the_draft_puts_each_level_under_its_own_heading_with_one_full_stop(db, treasurer):
    from app.services import report_publishing as publishing

    report = _keep(db, _automation(db), [
        _flag("fyi", "info", "Two budget versions agree."),
        _flag("ask-1", "ask", "No bank reconciliation for 2 accounts", "Operating; Reserve."),
        _flag("now-1", "now", "The bank charged an overdraft fee"),
    ])  # fmt: skip
    text = publishing.build_draft(db, report)
    heads = ("## What needs the board now", "## Questions for management", "## For information")
    now, ask, fyi = (text.index(h) for h in heads)
    assert now < ask < fyi
    assert "- Two budget versions agree." in text and ".." not in text


# --- Printing a published version -----------------------------------------------------------


def test_a_published_version_has_a_printable_page_for_paper_or_a_pdf(db, treasurer, other, client):
    report = _keep(db, _automation(db), OCTOBER)
    actor = Actor(treasurer)
    client.login(other.email)
    assert client.get(f"/reports/{report.id}/print").status_code == 404  # nothing published
    cases.update_draft(db, actor, report.id, text="One line sums it up.\n\n## Questions\n"
                       "- Ask for the reconciliation.\n- Ask about the transfer.")  # fmt: skip
    cases.publish(db, actor, report.id)
    cases.update_draft(db, actor, report.id, text="The second version.")
    cases.publish(db, actor, report.id)
    cases.set_visibility(db, actor, report.id, "board")
    page = client.get(f"/reports/{report.id}/print")
    assert page.status_code == 200 and "Version 2, published" in page.text
    assert "report-print.css" in page.text and "data-print" in page.text
    assert "The second version." in page.text
    # A reader gets the newest version only; the owner can print an earlier one.
    assert client.get(f"/reports/{report.id}/print?version=1").status_code == 404
    client.login(treasurer.email)
    first = client.get(f"/reports/{report.id}/print?version=1")
    assert "<h2>Questions</h2>" in first.text
    assert "<li>Ask for the reconciliation.</li>" in first.text
    assert f"/reports/{report.id}/print?version=1" in client.get(f"/reports/{report.id}").text


def test_a_report_s_words_read_as_headings_paragraphs_and_lists():
    from app.services import report_publishing as publishing

    got = publishing.blocks("Lead line\nwraps here.\n\n## Heading\n- one\n- two\nAfter.")
    assert [(b.kind, b.text, b.items) for b in got] == [
        ("paragraph", "Lead line wraps here.", ()),
        ("heading", "Heading", ()),
        ("list", "", ("one", "two")),
        ("paragraph", "After.", ()),
    ]


# --- The email's own lines and headline ----------------------------------------------------


def _month(db, auto, data, key, context):
    """A run's email lines checked against what it read, then its report kept."""
    flags = [_flag("over-Insurance", "info", "Insurance is $4,210.00 over its budget")]
    reading = reads.Reading(
        Role.BOARD,
        [reads.Source("r1", "budget_check", "Budget", "Insurance $4,210.00 over. "
                      "Check 10 is out of sequence with checks 156-161.", findings=flags)],
    )  # fmt: skip
    composed = sched.validate(db, auto, data, reading)
    run = AutomationRun(automation_id=auto.id, message_key=key, status="checking")
    db.add(run)
    db.flush()
    run.headline, run.facts = composed.headline, composed.lines
    report = report_service.keep_for_run(db, auto, run, reading, context, composed.raised)
    db.commit()
    return composed, report, reading


def _answer(headline="Insurance is over budget, and one check is out of sequence."):
    return {
        "nothing_to_say": False, "subject": "November", "headline": headline, "todos": [],
        "lines": [
            {"text": "Insurance is $4,210.00 over its budget.", "sources": ["r1"],
             "about": "over-Insurance", "level": "info"},
            {"text": "Check 10 is out of sequence with checks 156-161.", "sources": ["r1"],
             "about": "Check numbering", "level": "ask"},
        ],
    }  # fmt: skip


def test_an_email_line_of_its_own_is_a_finding_the_board_can_take_out(db, treasurer):
    auto = _automation(db)
    composed, report, _ = _month(db, auto, _answer(), "report:financial:2026-10-31", "October")
    assert composed.headline == "Insurance is over budget, and one check is out of sequence."
    assert len(composed.lines) == 2
    found = _by_key(report)
    assert set(found) == {"over-Insurance", "line-check-numbering"}  # one each, no repeat
    line = found["line-check-numbering"]
    assert line.level == "ask" and "Raised by the email's reading of Budget" in line.detail
    _reject(db, line, treasurer)
    # Next month the email names it the same way, sees it was taken out, and leaves it out.
    composed, november, reading = _month(db, auto, _answer(), NOV, "November")
    assert composed.lines == ["Insurance is $4,210.00 over its budget. (From: Budget)"]
    assert _by_key(november)["line-check-numbering"].state == "rejected"
    block = sched.findings_block(db, auto, reading)
    assert "- over-Insurance: Insurance is $4,210.00 over its budget" in block
    assert "- check numbering: Check 10 is out of sequence" in block
    assert "The board took this out (Not worth raising)." in block


def test_the_email_and_the_report_open_with_the_headline(db, treasurer):
    from app.models import EmailMessage
    from app.services import report_publishing as publishing
    from app.services import report_writing as writing

    auto = _automation(db)
    _, report, _ = _month(db, auto, _answer(), "report:financial:2026-10-31", "October")
    run = db.get(AutomationRun, report.run_id)
    run.automation = auto
    sched.deliver(db, run)
    db.commit()
    mail = db.scalar(select(EmailMessage).where(EmailMessage.kind == "automation_message"))
    first = mail.text_body.split("Insurance is over budget, and one check")[0]
    assert "Insurance is $4,210.00" not in first  # the headline comes before the lines
    # The write-up writes its own first sentence from what the run read, not the email's.
    assert "Insurance is over budget, and one check" not in writing.outline(db, report)
    assert publishing.build_draft(db, report).split("\n\n")[1].startswith("Insurance is over")
    # A headline with a figure nothing it read holds isn't kept.
    composed, _, _ = _month(db, auto, _answer("Insurance is $9,999.00 over."), NOV, "November")
    assert composed.headline == "" and composed.lines


def test_the_line_key_is_the_matter_s_words():
    assert sched.line_key("Check numbering") == "line-check-numbering"
    assert sched.line_key("", "Petty cash is $5,313.38, unusually large") == (
        "line-petty-cash-is-unusually-large"
    )


# --- The email is the report, and notes follow the matter -----------------------------------


def _budget_flag(fid, title):
    from app.services.finances import checks

    return {**_flag(fid, "info", title), "subjects": checks.subjects_for(fid)}


def test_the_owner_s_email_is_the_report_with_the_board_s_words_in_it(db, treasurer):
    from app.models import EmailMessage

    auto = _automation(db)
    report = _keep(db, auto, OCTOBER)
    found = _by_key(report)
    actor = Actor(treasurer)
    cases.decide(db, actor, found["over-Insurance"].id, cases.CONTEXT,
                 context="We renewed early through the broker.")  # fmt: skip
    _reject(db, found["transfer-unseen"], treasurer, "explained", "It went in on the 2nd.")
    run = db.get(AutomationRun, report.run_id)
    run.automation, run.headline = auto, "Insurance is the one to watch."
    run.facts = ["Insurance is the one to watch.", "A line the email writer wrote on its own."]
    sched.write_report(db, db.get(Report, report.id))
    sched.deliver(db, run)
    db.commit()
    mail = db.scalar(select(EmailMessage).where(EmailMessage.kind == "automation_message"))
    body = mail.text_body
    assert "A line the email writer wrote on its own." not in body  # the report, not its own
    assert "Insurance is the one to watch." in body
    assert "Insurance is $4,210.00 over its budget for the year." in body
    assert "We renewed early through the broker." in body
    assert "## Worth knowing" in body and "It went in on the 2nd." in body
    assert f"/reports/{report.id}" in body


def test_a_note_moves_when_the_checks_rename_its_finding_or_is_left_behind(db, treasurer):
    auto = _automation(db)
    oct_flags = [
        _budget_flag("over-Electric", "Electric is over its budget for the year"),
        _budget_flag("over-Insurance", "Insurance is over its budget for the year"),
    ]
    report = _keep(db, auto, oct_flags)
    found = _by_key(report)
    actor = Actor(treasurer)
    cases.decide(db, actor, found["over-Electric"].id, cases.CONTEXT,
                 context="ConEd billed two months at once.")  # fmt: skip
    cases.decide(db, actor, found["over-Insurance"].id, cases.CONTEXT,
                 context="Renewed early.")  # fmt: skip
    # New checks: Gas and Electric compared as one line, and insurance no longer checked.
    again = _keep(db, auto, [_budget_flag("over-Gas + Electric", "Gas + Electric is over")])
    now = _by_key(again)
    moved = now["over-Gas + Electric"]
    assert moved.context == "ConEd billed two months at once."
    assert "Carried over from" in moved.history
    assert now["over-Electric"].history.startswith("Moved to")
    view = cases.get_report(db, actor, again.id)
    assert view.left_behind == (("Insurance is over its budget for the year", "Renewed early."),)


def test_a_note_follows_the_matter_into_next_month_even_under_a_new_name(db, treasurer):
    auto = _automation(db)
    found = _by_key(_keep(db, auto, [_budget_flag("over-Pool", "Pool is over its budget")]))
    cases.decide(db, Actor(treasurer), found["over-Pool"].id, cases.CONTEXT,
                 context="One-time ladder repair.")  # fmt: skip
    november = _keep(db, auto, [_budget_flag("ahead-Pool", "Pool is ahead of its budget")],
                     key=NOV, context="November 2026")  # fmt: skip
    assert _by_key(november)["ahead-Pool"].context == "One-time ladder repair."


def test_a_run_writes_its_report_up_after_its_headline_so_the_report_isn_t_behind(
    db, treasurer, monkeypatch
):
    from app.services import report_writing as writing

    seen = []
    monkeypatch.setattr(writing, "write_up", lambda db, report, **kw: (
        seen.append(writing.outline(db, report)) or writing.keep(db, report, "Written.") or True
    ))  # fmt: skip
    auto = _automation(db)
    reading = reads.Reading(
        Role.BOARD, [reads.Source("r1", "budget_check", "Budget", "Insurance $4,210.00 over.",
                                  findings=OCTOBER)],
    )  # fmt: skip
    composed = sched.Composed(subject="October", headline="Insurance is the one to watch.",
                              lines=["Insurance is $4,210.00 over. (From: Budget)"])  # fmt: skip
    monkeypatch.setattr(sched, "compose", lambda *a, **kw: (composed, reading))
    run = AutomationRun(automation_id=auto.id, message_key="report:financial:2026-10-31",
                        status="waiting_check", reason="October 2026")  # fmt: skip
    db.add(run)
    db.commit()
    run.automation = auto
    sched.run_one(db, run, sched.auto_svc.PassResult())
    report = db.scalar(select(Report).where(Report.run_id == run.id))
    assert not writing.is_behind(db, report)
    # The run keeps what it read, so its report is written from the month itself, and
    # the email opens as the report does.
    assert run.records == [{"key": "r1", "kind": "budget_check", "title": "Budget",
                            "text": "Insurance $4,210.00 over.", "calculated": False}]  # fmt: skip
    assert 'title="Budget"' in writing.records(db, report)
    assert "Insurance $4,210.00 over." in writing._prompt(db, report, "")
    assert run.headline == "Written." and run.subject == "Written"


def test_units_the_board_knows_about_are_kept_apart_from_the_others(db, treasurer):
    from app.services import report_writing as writing

    auto = _automation(db)
    report = _keep(db, auto, [
        _flag("unit-205", "info", "Unit 205 owes more than last report: $2,700.00"),
        _flag("unit-512", "ask", "Unit 512 fell further behind: $700.00 more than 30 days"),
        _flag("over-Insurance", "now", "Insurance is $4,210.00 over its budget for the year"),
    ])  # fmt: skip
    finding_service.add_context(db, _by_key(report)["unit-205"], "On a payment plan.")
    db.commit()
    text = writing.outline(db, report)
    known = text.split("Units in arrears the board already knows about")[1]
    assert "Unit 205 owes more" in known and "On a payment plan." in known
    assert "Unit 512" in text.split("Other units in arrears, that may need a look:")[1]
    findings = text.split("Findings:")[1].split("Units in arrears")[0]
    assert "Insurance" in findings and "Unit 205" not in findings and "Unit 512" not in findings
    # Next month the unit's finding carries what the board said.
    nov = _keep(db, auto, [_flag("unit-205", "info", "Unit 205 paid down its balance")],
                key="report:financial:2026-11-30", context="November 2026")  # fmt: skip
    assert _by_key(nov)["unit-205"].context == "On a payment plan."
    from app.services.finances import calculate

    assert calculate.watched_units(db) == frozenset({"205"})  # what the review follows


# --- The write-up reads the month, thinks first, and leaves out what isn't for the board ----


def test_the_outline_keeps_the_portal_s_own_notes_and_what_the_board_took_out_apart(db, treasurer):
    from app.services import report_writing as writing

    auto = _automation(db)
    report = _keep(db, auto, [
        _flag("over-Insurance", "now", "Insurance is $4,210.00 over its budget for the year"),
        _flag("units-unread", "info", "Arrears by unit couldn't be matched to the totals"),
        _flag("runway", "info", "Cash after approved bills is under half a month's spending"),
    ])  # fmt: skip
    _reject(db, _by_key(report)["runway"], treasurer, "not_worth")
    text = writing.outline(db, report)
    assert "Say how we're doing." in text.split("in their words:")[1]  # the board's own ask
    findings = text.split("Findings:")[1].split("\n\n")[0]
    assert "Insurance" in findings and "Arrears by unit" not in findings
    assert "Cash after approved bills" not in findings
    taken = text.split("Taken out by the board")[1].split("\n\n")[0]
    assert "Cash after approved bills" in taken and "Not worth raising" in taken
    notes = text.split("for the treasurer only")[1]
    assert "Arrears by unit couldn't be matched" in notes
    assert "Never put them in the report" in writing.SYSTEM.replace("\n", " ")


def test_a_run_s_write_up_thinks_and_may_search_and_a_page_s_stays_quick(
    db, treasurer, monkeypatch
):
    from app.services import explanations as ex
    from app.services import report_writing as writing

    auto = _automation(db)
    report = _keep(db, auto, OCTOBER)
    passage = ex.Passage("", "Minutes, October", None, "The board approved $1,250.00 for it.")
    monkeypatch.setattr(ex, "passages_for", lambda db, role, finding, since: [passage])

    class Searcher(_Writer):
        def ask(self, *, model, system, prompt, schema, max_tokens=None, **how):
            self.how = how
            if "run_tool" in how:
                self.found = how["run_tool"]("search_board_records", {"query": "approved"})
            return super().ask(model=model, system=system, prompt=prompt, schema=schema)

    # A run's own write-up may search the board's records, and may cite what it found.
    writer = Searcher(text="Insurance is over. The board approved $1,250.00 for it.")
    written, _ = writing.write(db, report, writer, "m", background=True)
    assert writer.how["tools"] == [writing.SEARCH_TOOL] and "effort" not in writer.how
    assert "The board approved $1,250.00" in writer.found
    assert "$1,250.00" in written.text
    # On a page it answers quickly, without searching, so it can't cite a search.
    writer = Searcher(text="Insurance is over. The board approved $1,250.00 for it.")
    with pytest.raises(writing.WritingError):
        writing.write(db, report, writer, "m")
    assert writer.how == {"effort": "low"}


def test_the_helper_runs_its_tools_then_answers_with_its_thinking_kept(monkeypatch):
    from types import SimpleNamespace as NS

    from app.services.helpers import runs

    sent = []

    class Stream:
        def __init__(self, msg):
            self.msg = msg

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            return self.msg

    usage = NS(input_tokens=5, output_tokens=2)
    turns = [
        NS(stop_reason="tool_use", model="m", usage=usage, content=[
            NS(type="thinking", text=""),
            NS(type="tool_use", id="t1", name="search", input={"query": "paving"}),
        ]),
        NS(stop_reason="end_turn", model="m", usage=usage,
           content=[NS(type="text", text='{"ok": true}')]),
    ]  # fmt: skip

    def stream(**kw):
        sent.append({**kw, "messages": list(kw["messages"])})
        return Stream(turns[len(sent) - 1])

    helper = runs.AnthropicHelper.__new__(runs.AnthropicHelper)
    helper.settings = runs.get_settings()
    helper.client = NS(messages=NS(stream=stream))
    calls = []
    reply = helper.ask(
        model="claude-sonnet-5-5", system="s", prompt="p", schema={"type": "object"},
        tools=[{"name": "search"}], run_tool=lambda n, a: calls.append(a) or "found it",
    )  # fmt: skip
    assert reply.data == {"ok": True} and calls == [{"query": "paving"}]
    assert reply.input_tokens == 10 and reply.output_tokens == 4  # both turns counted
    assert sent[0]["thinking"] == {"type": "adaptive"}
    assert sent[0]["output_config"]["effort"] == helper.settings.helper_effort
    second = sent[1]["messages"]
    assert second[1]["content"] is turns[0].content  # thinking and the call, as they came
    assert second[2]["content"][0]["content"] == "found it"


def test_a_run_reads_on_the_automation_model_and_a_preview_stays_quick(db, monkeypatch):
    from app.services import automations as auto_svc
    from app.services import weekly_review as wr

    asked = []

    class Reviewer:
        def review(self, *, system, prompt, schema=None):
            asked.append("quick")
            return wr.ModelReply({"ok": True})

        def review_deep(self, *, system, prompt, schema):
            asked.append("deep")
            return wr.ModelReply({"ok": True})

    monkeypatch.setattr(wr, "get_reviewer", lambda: Reviewer())
    auto_svc._ask(db, system="s", prompt="p", schema={}, what="running it", background=True)
    auto_svc._ask(db, system="s", prompt="p", schema={}, what="a preview")
    assert asked == ["deep", "quick"]


def test_the_subject_is_the_report_s_own_opening_cut_at_a_word():
    assert sched.subject_from("Cash is fine this month.") == "Cash is fine this month"
    long = "Management owes four answers, " * 8
    cut = sched.subject_from(long)
    assert len(cut) <= sched.MAX_SUBJECT + 3 and cut.endswith("answers...")


def test_a_todo_s_date_isn_t_stated_and_the_owner_s_note_is_worked_in(db, treasurer):
    from app.services import report_writing as writing

    auto = _automation(db)
    report = _keep(db, auto, OCTOBER)
    found = _by_key(report)
    cases.decide(db, Actor(treasurer), found["norec-Reserve"].id, cases.TODO,
                 owner="management")  # fmt: skip
    report.owner_note = "We'd like management's advice on the oldest balances."
    db.commit()
    text = writing.outline(db, report)
    line = next(ln for ln in text.splitlines() if "No bank reconciliation" in ln)
    assert "Being done: todo for Management." in line and " due " not in line
    assert "work each part in where it belongs" in text
    assert "word for word" not in text


def test_a_finding_the_board_took_out_isn_t_left_behind_when_it_stops_being_raised(db, treasurer):
    auto = _automation(db)
    report = _keep(db, auto, OCTOBER)
    found = _by_key(report)
    _reject(db, found["over-Accounting"], treasurer, "explained", "The audit cost more.")
    cases.decide(db, Actor(treasurer), found["over-Insurance"].id, cases.CONTEXT,
                 context="Renewed early.")  # fmt: skip
    again = _keep(db, auto, [f for f in OCTOBER if f["id"] == "norec-Reserve"])
    titles = [f.title for f in finding_service.stranded(again)]
    assert any("Insurance" in t for t in titles)
    assert not any("Accounting" in t for t in titles)
