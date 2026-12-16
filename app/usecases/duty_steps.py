"""Use cases for the steps of a duty: add one, link an existing duty as one, unlink one,
and delete a duty or a step.

See app/services/duty_steps.py for what a step is.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.models import Duty
from app.permissions import Perm
from app.services import duty_automations, duty_steps
from app.services.duties import DutyError
from app.usecases.base import Actor, Done, NotFound, UseCaseError


def _duty(db: Session, duty_id: int) -> Duty:
    duty = db.scalar(select(Duty).where(Duty.id == duty_id))
    if duty is None:
        raise NotFound("That duty isn't on the calendar any more.")
    return duty


def _offset(days: int, when: str) -> int:
    if days < 0:
        raise UseCaseError("Enter the number of days as 0 or more.")
    if when not in ("before", "after"):
        raise UseCaseError("Choose before or after the deadline.")
    return days if when == "before" else -days


def add_step(
    db: Session,
    actor: Actor,
    parent_id: int,
    *,
    title: str,
    days: int,
    when: str = "before",
    hard_deadline: bool = False,
) -> Done:
    """A new duty, dated `days` before (or after) the parent's deadline. It starts with
    the parent's owners; they can be changed on the step's own page."""
    actor.require(Perm.DUTIES_MANAGE)
    parent = _duty(db, parent_id)
    title = " ".join(title.split())[:200]
    if not title:
        raise UseCaseError("Give the step a title.")
    if db.scalar(select(Duty).where(Duty.title.ilike(title))) is not None:
        raise UseCaseError(f'There is already a duty called "{title}".')
    step = Duty(
        title=title,
        details="",
        owners=list(parent.owners),
        hard_deadline=hard_deadline,
        created_by_id=actor.user.id,
    )
    try:
        duty_steps.place(step, parent, _offset(days, when))
    except DutyError as exc:
        raise UseCaseError(str(exc)) from None
    db.add(step)
    db.flush()
    audit(db, "duty.step_added", actor=actor.user, target_type="duty", target_id=step.id,
          ip=actor.ip, parent=parent.id, offset_days=step.offset_days)  # fmt: skip
    db.commit()
    return Done(f"Added: {title}, {duty_steps.offset_label(step.offset_days).lower()}.", step.id)


def link_step(db: Session, actor: Actor, parent_id: int, step_id: int) -> Done:
    """Make an existing duty a step of this one, at the distance its date already has
    from the deadline. Its due dates stay where they are, except that it now repeats
    with the deadline."""
    actor.require(Perm.DUTIES_MANAGE)
    parent, step = _duty(db, parent_id), _duty(db, step_id)
    if step.parent_id is not None:
        raise UseCaseError(f'"{step.title}" is already a step of "{step.parent.title}".')
    try:
        duty_steps.place(step, parent, duty_steps.nearest_offset(parent, step.first_due))
    except DutyError as exc:
        raise UseCaseError(str(exc)) from None
    audit(db, "duty.step_linked", actor=actor.user, target_type="duty", target_id=step.id,
          ip=actor.ip, parent=parent.id, offset_days=step.offset_days)  # fmt: skip
    db.commit()
    label = duty_steps.offset_label(step.offset_days).lower()
    return Done(f'"{step.title}" is now a step, {label}.', step.id)


def unlink_step(db: Session, actor: Actor, step_id: int) -> Done:
    """Make a step a duty of its own again. Its dates and anything marked done stay."""
    actor.require(Perm.DUTIES_MANAGE)
    step = _duty(db, step_id)
    parent = step.parent
    if parent is None:
        raise UseCaseError(f'"{step.title}" isn\'t a step of another duty.')
    duty_steps.unlink(step)
    audit(db, "duty.step_unlinked", actor=actor.user, target_type="duty", target_id=step.id,
          ip=actor.ip, parent=parent.id)  # fmt: skip
    db.commit()
    return Done(f'"{step.title}" is a duty of its own again.', step.id)


def delete_duty(db: Session, actor: Actor, duty_id: int) -> Done:
    """Take a duty off the calendar. A duty's steps go with it, since they only make
    sense counted back from its deadline; a step goes alone. To keep a step, make it a
    duty of its own first."""
    actor.require(Perm.DUTIES_MANAGE)
    duty = _duty(db, duty_id)
    parent = duty.parent
    steps = list(duty.steps)
    for gone in (*steps, duty):
        duty_automations.duty_removed(db, gone)
    for step in steps:
        audit(db, "duty.deleted", actor=actor.user, target_type="duty", target_id=step.id,
              ip=actor.ip, parent=duty.id)  # fmt: skip
        db.delete(step)
    audit(db, "duty.deleted", actor=actor.user, target_type="duty", target_id=duty.id,
          ip=actor.ip, **({"parent": parent.id} if parent else {}), steps=len(steps))  # fmt: skip
    db.delete(duty)
    db.commit()
    if parent is not None:
        return Done(f'Deleted the step "{duty.title}".', parent.id)
    if steps:
        n = len(steps)
        return Done(f'Deleted "{duty.title}" and its {n} step{"" if n == 1 else "s"}.')
    return Done(f'Deleted "{duty.title}".')
