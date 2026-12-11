"""Use cases for automations: write one in plain words, read back the card it became and
confirm it, pause, turn off or rewrite it, try it on recent mail, and approve or decline
a forward that waits for the board. What runs, and what the code keeps for itself, is in
app/services/automations.py.

The board and management may write automations (Perm.AUTOMATIONS_MANAGE). Every action
an automation has today reaches only management, so management may write any of them;
an action that reaches owners would need the board. Only the board approves forwards
(Perm.AUTOMATIONS_APPROVE).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.models import Automation, AutomationRun, as_utc
from app.permissions import Perm, has_perm
from app.services import automations as svc
from app.services.reservations import tz
from app.usecases.base import Actor, Done, NotFound, Person, UseCaseError

MAX_WROTE = svc.MAX_WROTE

STATUS_WORDS = {
    svc.DRAFT: "Not on yet: check the card and turn it on",
    svc.ON: "On",
    svc.PAUSED: "Paused",
    svc.OFF: "Off",
}
RUN_WORDS = {
    svc.WAITING_CHECK: "Waiting to be checked",
    svc.CHECKING: "Being checked",
    svc.SKIPPED: "Not forwarded",
    svc.WAITING_APPROVAL: "Waiting for a board member's approval",
    svc.SENDING: "Sending",
    svc.SENT: "Forwarded to management",
    svc.DECLINED: "Declined",
    svc.FAILED: "Couldn't be sent",
}


@dataclass(frozen=True)
class RunView:
    id: int
    automation_id: int
    automation_name: str
    subject: str
    from_email: str
    when: str  # "December 11 at 2:05 PM", in the community's time
    status: str
    status_words: str
    reason: str
    quote: str
    facts: tuple[str, ...]
    note: str
    decided_by: Person | None
    may_decide: bool  # waiting, and the person may approve


@dataclass(frozen=True)
class AutomationView:
    id: int
    name: str
    wrote: str
    senders: tuple[str, ...]
    test: str
    note_ask: str
    status: str
    status_words: str
    approvals_left: int
    builtin: str
    created_by: Person | None
    runs: tuple[RunView, ...] = ()


@dataclass(frozen=True)
class TrialView:
    subject: str
    from_email: str
    when: str
    fits: bool
    why: str
    note: str


def _enabled() -> None:
    if not svc.enabled():
        raise NotFound("Automations are turned off.")


def _when(at: datetime) -> str:
    local = as_utc(at).astimezone(tz())
    return f"{local:%B} {local.day} at {local:%-I:%M %p}"


def _run_view(run: AutomationRun, actor: Actor) -> RunView:
    return RunView(
        id=run.id,
        automation_id=run.automation_id,
        automation_name=run.automation.name,
        subject=run.subject,
        from_email=run.from_email,
        when=_when(run.created_at),
        status=run.status,
        status_words=RUN_WORDS.get(run.status, run.status),
        reason=run.reason,
        quote=run.quote,
        facts=tuple(run.facts or []),
        note=run.note,
        decided_by=Person.of(run.decided_by),
        may_decide=run.status == svc.WAITING_APPROVAL
        and has_perm(actor.user, Perm.AUTOMATIONS_APPROVE),
    )


def _view(row: Automation, actor: Actor, runs: list[AutomationRun] | None = None) -> AutomationView:
    return AutomationView(
        id=row.id,
        name=row.name,
        wrote=row.wrote,
        senders=tuple(row.senders or []),
        test=row.test,
        note_ask=row.note_ask,
        status=row.status,
        status_words=STATUS_WORDS.get(row.status, row.status),
        approvals_left=row.approvals_left,
        builtin=row.builtin,
        created_by=Person.of(row.created_by),
        runs=tuple(_run_view(r, actor) for r in runs or []),
    )


def _get(db: Session, automation_id: int) -> Automation:
    row = db.get(Automation, automation_id)
    if row is None:
        raise NotFound("There's no such automation.")
    return row


def _get_run(db: Session, run_id: int) -> AutomationRun:
    run = db.get(AutomationRun, run_id)
    if run is None:
        raise NotFound("There's no such forward.")
    return run


def everything(db: Session, actor: Actor) -> tuple[AutomationView, ...]:
    """Every automation, the ones on first."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    order = {svc.ON: 0, svc.DRAFT: 1, svc.PAUSED: 2, svc.OFF: 3}
    rows = db.scalars(select(Automation).order_by(Automation.created_at.desc())).all()
    return tuple(_view(r, actor) for r in sorted(rows, key=lambda r: order.get(r.status, 9)))


def waiting(db: Session, actor: Actor) -> tuple[RunView, ...]:
    """Forwards waiting for a board member's approval."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    runs = db.scalars(
        select(AutomationRun)
        .where(AutomationRun.status == svc.WAITING_APPROVAL)
        .order_by(AutomationRun.created_at)
    ).all()
    return tuple(_run_view(r, actor) for r in runs)


def one(db: Session, actor: Actor, automation_id: int, runs: int = 50) -> AutomationView:
    """One automation's card, and what it did with the mail it looked at, newest first."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id)
    recent = db.scalars(
        select(AutomationRun)
        .where(AutomationRun.automation_id == row.id)
        .order_by(AutomationRun.created_at.desc(), AutomationRun.id.desc())
        .limit(runs)
    ).all()
    return _view(row, actor, list(recent))


def _compile(db: Session, wrote: str) -> svc.Card:
    try:
        return svc.compile_card(db, wrote)
    except svc.CompileError as exc:
        raise UseCaseError(str(exc)) from exc


def write(db: Session, actor: Actor, *, wrote: str) -> Done:
    """Turn what someone wrote into a card to check. Nothing runs until it's turned on."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    card = _compile(db, wrote)
    row = svc.save_draft(db, actor.user, wrote, card)
    audit(db, "automation.written", actor=actor.user, ip=actor.ip,
          target_type="automation", target_id=row.id, name=row.name)  # fmt: skip
    db.commit()
    return Done("Here's what it will do. Check it, then turn it on.", row.id)


def rewrite(db: Session, actor: Actor, automation_id: int, *, wrote: str) -> Done:
    """Change an automation by changing its words. One that was on waits for a new yes."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id)
    was_on = row.status == svc.ON
    card = _compile(db, wrote)
    svc.update_from_words(db, row, wrote, card)
    audit(db, "automation.rewritten", actor=actor.user, ip=actor.ip,
          target_type="automation", target_id=row.id, name=row.name)  # fmt: skip
    db.commit()
    if was_on:
        return Done("Saved. Check the new card, then turn it back on.", row.id)
    return Done("Saved. Check the card, then turn it on.", row.id)


def set_status(db: Session, actor: Actor, automation_id: int, *, status: str) -> Done:
    """Turn it on, pause it, or turn it off."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id)
    try:
        svc.set_status(row, status)
    except svc.RunError as exc:
        raise UseCaseError(str(exc)) from exc
    audit(db, f"automation.{status}", actor=actor.user, ip=actor.ip,
          target_type="automation", target_id=row.id)  # fmt: skip
    db.commit()
    words = {
        svc.ON: "It's on. It looks at new mail each hour.",
        svc.PAUSED: "Paused. Mail it already caught waits until you turn it back on.",
        svc.OFF: "Turned off. It won't look at any more mail.",
    }
    return Done(words[status], row.id)


def try_it(db: Session, actor: Actor, automation_id: int) -> tuple[TrialView, ...]:
    """What it would do with the latest mail the portal kept from its senders. Sends nothing."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id)
    try:
        trials = svc.try_on_recent(db, row)
    except svc.CompileError as exc:
        raise UseCaseError(str(exc)) from exc
    return tuple(
        TrialView(t.subject, t.from_email, _when(t.received_at), t.fits, t.why, t.note)
        for t in trials
    )


def run(db: Session, actor: Actor, run_id: int) -> RunView:
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    return _run_view(_get_run(db, run_id), actor)


def decide(db: Session, actor: Actor, run_id: int, *, approve: bool) -> Done:
    """A board member's yes or no on a forward that waits for one."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_APPROVE)
    r = _get_run(db, run_id)
    try:
        if approve:
            svc.approve(db, r, actor.user)
        else:
            svc.decline(db, r, actor.user)
    except svc.RunError as exc:
        raise UseCaseError(str(exc)) from exc
    audit(db, "automation.forward_approved" if approve else "automation.forward_declined",
          actor=actor.user, ip=actor.ip, target_type="automation_run", target_id=r.id)  # fmt: skip
    db.commit()
    if not approve:
        return Done("Declined. It won't be sent.", r.id)
    if r.status == svc.SENT:
        return Done("Forwarded to management.", r.id)
    return Done(f"It couldn't be sent: {r.reason}", r.id)
