"""Automations tied to a duty: the engine that starts their runs.

A duty is the *what* (a job, its dates, its owners, whether each date is done); an
automation is the *how*. An automation with a duty (`Automation.duty_id`, trigger "duty")
uses a skill (app/services/helpers/skills.py) to prepare one occurrence of the duty, and
keeps what it made as that run's packet: a head start and its items. Its trigger
(app/services/duty_triggers.py) says when it starts; its mode says how far it goes on
its own:

- "ready" (get it ready): everything waits in the packet. Each email waits for a board
  member's Send.
- "do" (do it for us): its emails to the duty's own people go once it's ready, after the
  first `approvals_left` that wait for a board member's Send.

Either way, a run never marks the duty done, and its emails reach only the board or the
duty's own board members and administrators (app/services/helpers/delivery.py), never an
address from the words or a record, and never owners.

This module finds what's due, creates each run once per occurrence and hands it to
app/services/helpers/runs.py, which runs the skill. The use cases in
app/usecases/head_starts.py are how people choose, start and act on them.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import utcnow
from app.models import Automation, Duty, DutyInstance, HeadStart, User
from app.services import duty_triggers as triggers
from app.services.helpers import skills

DUTY = "duty"  # the trigger and action columns of a duty automation
READY, DO = "ready", "do"
MODES = (READY, DO)
ON, PAUSED, OFF = "on", "paused", "off"
AUDIENCES = ("board", "duty")


# --- Reading ------------------------------------------------------------------------------


def for_duty(db: Session, duty_id: int, *, live_only: bool = True) -> list[Automation]:
    """The automations tied to a duty, oldest first; with live_only, not turned off."""
    q = select(Automation).where(Automation.duty_id == duty_id, Automation.trigger == DUTY)
    if live_only:
        q = q.where(Automation.status != OFF)
    return list(db.scalars(q.order_by(Automation.id)))


def skill_automation(db: Session, duty_id: int, *, live_only: bool = True) -> Automation | None:
    """The duty's automation that uses a skill: the one the duty's page shows."""
    return next(
        (a for a in for_duty(db, duty_id, live_only=live_only) if skills.get(a.skill)), None
    )


def sends_itself(auto: Automation | None) -> bool:
    """Whether its emails to the duty's people go once it's ready, with no press."""
    return auto is not None and auto.mode == DO and (auto.approvals_left or 0) <= 0


def audience(auto: Automation | None) -> str:
    groups = (auto.recipients or []) if auto is not None else []
    return groups[0] if groups and groups[0] in AUDIENCES else "board"


def step_title(db: Session, auto: Automation) -> str:
    trigger = auto.schedule or {}
    if trigger.get("on") != triggers.STEP_DONE:
        return ""
    step = db.get(Duty, trigger.get("step"))
    return step.title if step is not None else ""


def describe(db: Session, auto: Automation) -> str:
    """The automation as one sentence: when, which skill, for whom, how far it goes."""
    skill = skills.get(auto.skill)
    when = triggers.describe(auto.schedule or {}, step_title(db, auto))
    what = skill.name.lower() if skill else "prepare it"
    who = "this duty's people" if audience(auto) == "duty" else "the board"
    if auto.mode == DO:
        how = (
            "and email it on its own"
            if sends_itself(auto)
            else f"and ask a board member before its next {auto.approvals_left} emails"
        )
    else:
        how = "and leave it ready for a board member to send"
    return f"{when}, Hunter will {what} for {who}, {how}."


# --- Setting one up ----------------------------------------------------------------------


def set_skill(
    db: Session, duty: Duty, *, skill_key: str, note: str, by: User | None
) -> Automation | None:
    """Give the duty a skill (or none), as the automation that uses it. Keeps the
    automation it had (so its packets stay with it); a new skill starts from the skill's
    suggested trigger, dial and audience. The caller audits and commits."""
    current = skill_automation(db, duty.id, live_only=False)
    if not skill_key:
        if current is not None and current.status != OFF:
            current.status = OFF
        return current
    skill = skills.get(skill_key)
    if skill is None:
        raise ValueError(skill_key)
    if current is None:
        current = Automation(
            name=skill.name, wrote="", senders=[], test="", note_ask="", action=DUTY,
            trigger=DUTY, duty_id=duty.id, created_by_id=by.id if by else None,
            approvals_left=0, status=OFF, skill="",
        )  # fmt: skip
        db.add(current)
    if current.skill != skill.key:
        current.skill = skill.key
        current.name = skill.name
        current.schedule = dict(skill.suggested.trigger)
        current.mode = skill.suggested.mode
        current.recipients = [skill.suggested.audience]
        current.approvals_left = 0
    current.ask = note
    if current.status != ON:
        current.status = ON
        current.turned_on_at = utcnow()
    db.flush()
    return current


def set_trigger(db: Session, auto: Automation, raw: dict) -> dict:
    """Change when it starts. Raises TriggerError. The caller audits and commits."""
    trigger = triggers.check(raw)
    if trigger["on"] == triggers.STEP_DONE:
        step = db.get(Duty, trigger["step"])
        if step is None or auto.duty is None or not triggers.same_job(auto.duty, step):
            raise triggers.TriggerError("Choose this duty or one of its job's steps.")
    auto.schedule = trigger
    return trigger


def duty_removed(db: Session, duty: Duty) -> int:
    """Before a duty is deleted: pause its automations, so they neither vanish nor run
    untied, and say why on each. The caller commits. Returns how many."""
    paused = 0
    for auto in for_duty(db, duty.id):
        auto.status = PAUSED
        auto.wrote = f'Paused: its duty "{duty.title}" was deleted.'
        paused += 1
    return paused


# --- Starting runs -------------------------------------------------------------------------


def has_run(db: Session, auto: Automation, due: date) -> bool:
    return (
        db.scalar(
            select(HeadStart.id).where(HeadStart.automation_id == auto.id, HeadStart.due == due)
        )
        is not None
    )


def start(
    db: Session,
    auto: Automation,
    due: date,
    *,
    note: str = "",
    by: User | None = None,
    why: str = "",
) -> HeadStart:
    """Create one waiting run of the automation for an occurrence. The caller commits and
    hands its id to the background (or the worker picks it up)."""
    head_start = HeadStart(
        duty_id=auto.duty_id,
        automation_id=auto.id,
        due=due,
        recipe=auto.skill,
        note=(note or auto.ask or "").strip(),
        started_by_id=by.id if by else None,
    )
    db.add(head_start)
    db.flush()
    audit(
        db,
        "head_start.started",
        actor=by,
        target_type="duty",
        target_id=auto.duty_id,
        head_start=head_start.id,
        automation=auto.id,
        recipe=auto.skill,
        due=due.isoformat(),
        **({"automatic": True, "trigger": why} if by is None else {}),
    )
    return head_start


def _live(db: Session) -> list[Automation]:
    return list(
        db.scalars(
            select(Automation)
            .where(
                Automation.trigger == DUTY,
                Automation.status == ON,
                Automation.duty_id.is_not(None),
            )
            .order_by(Automation.id)
        )
    )


def start_due(db: Session, on: date | None = None) -> list[int]:
    """For the worker: start each duty automation whose "due" trigger has come, once per
    occurrence (one already run, by its trigger or a board member's press, isn't run
    again). Returns the new runs' ids."""
    from app.services import duties

    on = on or duties.local_today()
    marked = duties.marked(db)
    started = []
    for auto in _live(db):
        if skills.get(auto.skill) is None or auto.duty is None:
            continue
        due = triggers.due_on(
            auto.schedule or {}, auto.duty, on, marked.get(auto.duty_id, {}), duties.occurrences
        )
        if due is None or has_run(db, auto, due):
            continue
        started.append(start(db, auto, due, why=triggers.DUE).id)
    db.commit()
    return started


def on_marked(db: Session, marked: Duty, due: date) -> list[int]:
    """When a due date of a duty is marked done: start each automation of the same job
    whose trigger watches that duty, for its matching occurrence, once. The caller
    commits; the worker runs them (app/services/helpers/runs.pick_up)."""
    from app.services import duties

    job = marked.parent_id or marked.id
    started = []
    for auto in _live(db):
        if skills.get(auto.skill) is None or auto.duty is None:
            continue
        if (auto.duty.parent_id or auto.duty.id) != job:
            continue
        occurrence = triggers.after_marked(auto.schedule or {}, auto.duty, marked, due)
        if occurrence is None or has_run(db, auto, occurrence):
            continue
        if next(duties.occurrences(auto.duty, occurrence, occurrence), None) != occurrence:
            continue  # not one of its own due dates (its schedule changed)
        if db.scalar(
            select(DutyInstance.id).where(
                DutyInstance.duty_id == auto.duty_id, DutyInstance.due == occurrence
            )
        ):
            continue  # already done: nothing to prepare
        started.append(start(db, auto, occurrence, why=triggers.STEP_DONE).id)
    return started


def next_open(db: Session, auto: Automation | None, duty: Duty, today: date) -> date | None:
    """The occurrence Run now prepares: for an automation that starts itself on due dates,
    the latest one that has come (within the catch-up) and isn't done; otherwise, the
    duty's next open due date (an overdue one first)."""
    from app.services import duties

    done = duties.marked(db).get(duty.id, {})
    trigger = (auto.schedule or {}) if auto is not None else {}
    if trigger.get("on") == triggers.DUE and int(trigger.get("days", 0)) == 0:
        came = [
            d for d in duties.occurrences(duty, today - triggers.CATCH_UP, today) if d not in done
        ]
        if came:
            return came[-1]
    return duties.next_due(duty, today, done)
