"""Use cases for Hunter's head start on a duty: choose the skill Hunter uses for it (an
automation tied to the duty), say when it starts, run it now, ask for a change, and act on
what it proposes (send the email, set an item aside, download the file).

Nothing here sends anything without a board member pressing the button for that item,
except an automation set to "do it for us" once its approvals are used up, and nothing
marks the duty done: that stays the board's own act on the Duties page.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import utcnow
from app.models import Automation, Duty, HeadStart, HeadStartItem, User
from app.permissions import Perm
from app.services import automations as auto_service
from app.services import duties as duty_service
from app.services import duty_automations as automations
from app.services import duty_triggers as triggers
from app.services.helpers import delivery, sheet, skills
from app.usecases.base import Actor, Done, NotFound, Person, UseCaseError, plain

MAX_NOTE = 2000
WORKING = ("waiting", "working")


# --- What callers get back ---------------------------------------------------------------


@dataclass(frozen=True)
class ItemView:
    """One thing a head start proposes: a file, an email, a page, a question or a note."""

    id: int
    kind: str
    title: str
    body: str
    subject: str
    audience: str
    data: dict[str, Any]
    status: str
    decided_by: Person | None
    decided_at: datetime | None

    @classmethod
    def of(cls, item: HeadStartItem) -> ItemView:
        return cls(
            id=item.id,
            kind=item.kind,
            title=item.title,
            body=item.body,
            subject=item.subject,
            audience=item.audience,
            data=plain(item.data or {}),
            status=item.status,
            decided_by=Person.of(item.decided_by),
            decided_at=item.decided_at,
        )


@dataclass(frozen=True)
class HeadStartView:
    id: int
    duty_id: int
    due: date
    recipe: str
    status: str
    summary: str
    cost_micros: int
    started_by: Person | None
    finished_at: datetime | None
    items: tuple[ItemView, ...]

    @classmethod
    def of(cls, h: HeadStart) -> HeadStartView:
        return cls(
            id=h.id,
            duty_id=h.duty_id,
            due=h.due,
            recipe=h.recipe,
            status=h.status,
            summary=h.summary,
            cost_micros=h.cost_micros or 0,
            started_by=Person.of(h.started_by),
            finished_at=h.finished_at,
            items=tuple(ItemView.of(i) for i in h.items),
        )


@dataclass(frozen=True)
class PageView:
    """A page item (the month's newsletter) with the duty it was prepared for."""

    item: ItemView
    duty_id: int
    duty_title: str


def _duty(db: Session, duty_id: int) -> Duty:
    duty = db.scalar(select(Duty).where(Duty.id == duty_id))
    if duty is None:
        raise NotFound("That duty isn't on the calendar any more.")
    return duty


def _item(db: Session, item_id: int) -> HeadStartItem:
    item = db.scalar(select(HeadStartItem).where(HeadStartItem.id == item_id))
    if item is None or item.head_start.status == "replaced":
        raise NotFound("That isn't there any more: Hunter has prepared a newer one.")
    return item


def _note(text: str) -> str:
    return text.strip()[:MAX_NOTE]


@dataclass(frozen=True)
class SkillView:
    """Something Hunter can prepare for a duty."""

    key: str
    name: str
    button: str
    reads: str
    proposes: str


@dataclass(frozen=True)
class StepChoice:
    """A duty of the same job whose being marked done can start the automation."""

    id: int
    title: str


@dataclass(frozen=True)
class AutomationView:
    """The automation tied to a duty, as its duty's page shows it."""

    id: int
    skill: SkillView
    note: str
    trigger: dict[str, Any]
    when: str
    sentence: str
    mode: str
    audience: str
    sends_itself: bool
    approvals_left: int
    status: str


@dataclass(frozen=True)
class DutyHelpView:
    """Everything the duty's page shows of Hunter's head start."""

    skills: tuple[SkillView, ...]
    automation: AutomationView | None
    head_start: HeadStartView | None
    next_open: date | None
    duty_people: tuple[str, ...]
    steps: tuple[StepChoice, ...]


def _skill_view(skill: skills.Skill) -> SkillView:
    return SkillView(skill.key, skill.name, skill.button, skill.reads, skill.proposes)


def _automation_view(db: Session, auto: Automation) -> AutomationView:
    trigger = dict(auto.schedule or {})
    return AutomationView(
        id=auto.id,
        skill=_skill_view(skills.get(auto.skill)),
        note=auto.ask or "",
        trigger=trigger,
        when=triggers.describe(trigger, automations.step_title(db, auto)),
        sentence=automations.describe(db, auto),
        mode=auto.mode,
        audience=automations.audience(auto),
        sends_itself=automations.sends_itself(auto),
        approvals_left=auto.approvals_left or 0,
        status=auto.status,
    )


def _job_steps(duty: Duty) -> tuple[StepChoice, ...]:
    """The duties of this duty's job: the duty itself (or its parent) and its steps."""
    top = duty.parent or duty
    found = [top, *sorted(top.steps, key=lambda d: (-(d.offset_days or 0), d.id))]
    return tuple(StepChoice(d.id, d.title) for d in found)


def help_for(db: Session, actor: Actor, duty_id: int) -> DutyHelpView:
    """What the duty's page shows of Hunter's head start (board members only)."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    auto = automations.skill_automation(db, duty.id)
    today = duty_service.local_today()
    return DutyHelpView(
        skills=tuple(_skill_view(k) for k in skills.SKILLS.values()),
        automation=None if auto is None else _automation_view(db, auto),
        head_start=current(db, actor, duty.id),
        next_open=None if auto is None else automations.next_open(db, auto, duty, today),
        duty_people=tuple(delivery.name_of(u) for u in delivery.duty_people(db, duty.owners)),
        steps=_job_steps(duty),
    )


def set_skill(db: Session, actor: Actor, duty_id: int, *, skill: str, note: str) -> Done:
    """Choose what Hunter prepares for this duty (or nothing), with the board's note. It's
    kept as an automation tied to the duty, which starts from the skill's suggested
    trigger and dial."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    if skill and skills.get(skill) is None:
        raise UseCaseError("Choose one of the things Hunter can prepare.")
    auto = automations.set_skill(
        db, duty, skill_key=skill, note=_note(note) if skill else "", by=actor.user
    )
    audit(
        db,
        "duty.helper_set",
        actor=actor.user,
        target_type="duty",
        target_id=duty.id,
        ip=actor.ip,
        recipe=skill,
        automation=auto.id if auto is not None else None,
    )
    db.commit()
    if not skill:
        return Done("Hunter won't prepare anything for this duty.", duty.id)
    return Done(f"Hunter can now prepare this: {skills.get(skill).name.lower()}.", duty.id)


def set_trigger(db: Session, actor: Actor, duty_id: int, *, trigger: dict[str, Any]) -> Done:
    """Say when Hunter starts the duty's automation: a number of days before each due
    date, when a step of the job is marked done, or only when someone presses Run now."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    auto = automations.skill_automation(db, duty.id)
    if auto is None:
        raise UseCaseError("Choose what Hunter should prepare for this duty first.")
    try:
        chosen = automations.set_trigger(db, auto, trigger)
    except triggers.TriggerError as exc:
        raise UseCaseError(str(exc)) from None
    audit(
        db,
        "automation.trigger_set",
        actor=actor.user,
        target_type="automation",
        target_id=auto.id,
        ip=actor.ip,
        trigger=chosen,
    )
    db.commit()
    when = triggers.describe(chosen, automations.step_title(db, auto))
    return Done(f"Saved. {when}, Hunter will start it.", duty.id)


def set_paused(db: Session, actor: Actor, duty_id: int, *, paused: bool) -> Done:
    """Pause the duty's automation (it stops starting itself; Run now still works) or
    turn it back on."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    auto = automations.skill_automation(db, duty.id)
    if auto is None:
        raise UseCaseError("This duty has no automation to pause.")
    want = automations.PAUSED if paused else automations.ON
    if auto.status != want:
        auto_service.set_status(auto, want)
        audit(db, f"automation.{want}", actor=actor.user, target_type="automation",
              target_id=auto.id, ip=actor.ip, where="duty")  # fmt: skip
        db.commit()
    if paused:
        return Done("Paused. It won't start on its own until you turn it back on.", auto.id)
    return Done("It's on again.", auto.id)


def current(db: Session, actor: Actor, duty_id: int) -> HeadStartView | None:
    """The head start the duty's page shows: the newest one not replaced."""
    actor.require(Perm.HEAD_STARTS)
    found = db.scalar(
        select(HeadStart)
        .where(HeadStart.duty_id == duty_id, HeadStart.status != "replaced")
        .order_by(HeadStart.id.desc())
        .limit(1)
    )
    return None if found is None else HeadStartView.of(found)


def start(
    db: Session, actor: Actor, duty_id: int, *, change: str = "", due: date | None = None
) -> Done:
    """Run the duty's automation now, for its next open due date (an overdue one first),
    or for `due`, one of its due dates (a redo of that one's packet). `change` is what
    the board wants different from the last one, read with its note."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    auto = automations.skill_automation(db, duty.id)
    if auto is None:
        raise UseCaseError("Choose what Hunter should prepare for this duty first.")
    today = duty_service.local_today()
    if due is not None and not duty_service.can_mark(duty, due, today):
        raise UseCaseError("That isn't one of this duty's due dates.")
    due = due or automations.next_open(db, auto, duty, today)
    if due is None:
        raise UseCaseError("This duty has no due date coming up for Hunter to prepare.")
    if db.scalar(
        select(HeadStart).where(HeadStart.duty_id == duty.id, HeadStart.status.in_(WORKING))
    ):
        raise UseCaseError("Hunter is already working on this one.")
    note = (auto.ask or "").strip()
    if change.strip():
        note = f"{note}\n\nWhat the board wants changed from the last draft:\n{_note(change)}"
    head_start = automations.start(db, auto, due, note=note, by=actor.user)
    db.commit()
    return Done("Hunter is on it. This page shows what it prepares when it's done.", head_start.id)


def _recipients(db: Session, item: HeadStartItem) -> list[User]:
    """Who an email goes to: the board, or the duty's own board members (delivery.py)."""
    return delivery.recipients(db, item)


def send_email(db: Session, actor: Actor, item_id: int, *, subject: str, body: str) -> Done:
    """Send a proposed email to its audience, with the words the board member approved
    and the head start's files attached."""
    actor.require(Perm.HEAD_STARTS)
    item = _item(db, item_id)
    if item.kind != "email":
        raise UseCaseError("Only an email can be sent.")
    if item.status != "proposed":
        raise UseCaseError("That email has already been sent or set aside.")
    subject, body = " ".join(subject.split())[:200], body.strip()[:20_000]
    if not subject or not body:
        raise UseCaseError("The email needs a subject and some words.")
    if not _recipients(db, item):
        raise UseCaseError("There's nobody to send it to.")
    sender = actor.user.full_name or actor.user.email
    people = delivery.send(
        db, item, subject=subject, body=body, sender=sender, by=actor.user, ip=actor.ip
    )
    _approved(item)
    db.commit()
    n = len(people)
    who = "the board" if item.audience == "board" else ", ".join(map(delivery.name_of, people))
    return Done(f"Sent to {who} ({n} {'person' if n == 1 else 'people'}).", item.id)


def _approved(item: HeadStartItem) -> None:
    """A board member sent one of a "do it for us" automation's emails to the duty's
    people: one fewer to approve before it sends them itself."""
    auto = item.head_start.automation
    if (
        auto is not None
        and auto.mode == automations.DO
        and item.audience == "duty"
        and (auto.approvals_left or 0) > 0
    ):
        auto.approvals_left -= 1


def page(db: Session, actor: Actor, item_id: int) -> PageView:
    """A page item (the newsletter), for a board member to read."""
    actor.require(Perm.HEAD_STARTS)
    item = db.scalar(select(HeadStartItem).where(HeadStartItem.id == item_id))
    if item is None or item.kind != "page":
        raise NotFound("That isn't there any more.")
    duty = item.head_start.duty
    return PageView(item=ItemView.of(item), duty_id=duty.id, duty_title=duty.title)


def set_aside(db: Session, actor: Actor, item_id: int) -> Done:
    actor.require(Perm.HEAD_STARTS)
    item = _item(db, item_id)
    if item.status != "proposed":
        raise UseCaseError("That has already been sent or set aside.")
    item.status, item.decided_by_id, item.decided_at = "set_aside", actor.user.id, utcnow()
    audit(
        db,
        "head_start.item_set_aside",
        actor=actor.user,
        target_type="head_start_item",
        target_id=item.id,
        ip=actor.ip,
        kind=item.kind,
    )
    db.commit()
    return Done("Set aside.", item.id)


def download(db: Session, actor: Actor, item_id: int) -> tuple[str, str, bytes]:
    """A file item, built now from its checked data: (filename, content type, bytes)."""
    actor.require(Perm.HEAD_STARTS)
    item = db.scalar(select(HeadStartItem).where(HeadStartItem.id == item_id))
    if item is None or item.kind != "file":
        raise NotFound("That file isn't there any more.")
    return sheet.filename(item.data), sheet.CONTENT_TYPE, sheet.build(item.data)
