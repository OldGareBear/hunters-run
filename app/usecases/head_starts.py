"""Use cases for Hunter's head start on a duty: choose what Hunter prepares for it, start
one, ask for a change, and act on what it proposes (send the email to the board, set an
item aside, download the file).

Nothing here sends anything without a board member pressing the button for that item, and
nothing marks the duty done: that stays the board's own act on the Duties page.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import utcnow
from app.email import outbox
from app.models import Duty, HeadStart, HeadStartItem, User
from app.permissions import Perm, Role
from app.services import duties as duty_service
from app.services.helpers import recipes, sheet
from app.usecases.base import Actor, Done, NotFound, UseCaseError

MAX_NOTE = 2000
WORKING = ("waiting", "working")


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


def set_recipe(db: Session, actor: Actor, duty_id: int, *, recipe: str, note: str) -> Done:
    """Choose what Hunter can prepare for this duty (or nothing), with the board's note."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    if recipe and recipes.get(recipe) is None:
        raise UseCaseError("Choose one of the things Hunter can prepare.")
    duty.helper_recipe, duty.helper_note = recipe, _note(note) if recipe else ""
    audit(
        db,
        "duty.helper_set",
        actor=actor.user,
        target_type="duty",
        target_id=duty.id,
        ip=actor.ip,
        recipe=recipe,
    )
    db.commit()
    if not recipe:
        return Done("Hunter won't prepare anything for this duty.", duty)
    return Done(f"Hunter can now prepare this: {recipes.get(recipe).name.lower()}.", duty)


def current(db: Session, duty: Duty) -> HeadStart | None:
    """The head start the duty's page shows: the newest one not replaced."""
    return db.scalar(
        select(HeadStart)
        .where(HeadStart.duty_id == duty.id, HeadStart.status != "replaced")
        .order_by(HeadStart.id.desc())
        .limit(1)
    )


def start(db: Session, actor: Actor, duty_id: int, *, change: str = "") -> Done:
    """Have Hunter prepare the duty's next open due date (an overdue one first). `change`
    is what the board wants different from the last one, read with the duty's note."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    recipe = recipes.get(duty.helper_recipe)
    if recipe is None:
        raise UseCaseError("Choose what Hunter should prepare for this duty first.")
    today = duty_service.local_today()
    due = duty_service.next_due(duty, today, duty_service.marked(db).get(duty.id))
    if due is None:
        raise UseCaseError("This duty has no due date coming up for Hunter to prepare.")
    if db.scalar(
        select(HeadStart).where(HeadStart.duty_id == duty.id, HeadStart.status.in_(WORKING))
    ):
        raise UseCaseError("Hunter is already working on this one.")
    note = duty.helper_note.strip()
    if change.strip():
        note = f"{note}\n\nWhat the board wants changed from the last draft:\n{_note(change)}"
    head_start = HeadStart(
        duty_id=duty.id, due=due, recipe=recipe.key, note=note.strip(), started_by_id=actor.user.id
    )
    db.add(head_start)
    db.flush()
    audit(
        db,
        "head_start.started",
        actor=actor.user,
        target_type="duty",
        target_id=duty.id,
        ip=actor.ip,
        head_start=head_start.id,
        recipe=recipe.key,
        due=due.isoformat(),
    )
    db.commit()
    return Done("Hunter is on it. This page shows what it prepares when it's done.", head_start)


def _board(db: Session) -> list[User]:
    return list(
        db.scalars(
            select(User)
            .where(User.is_active.is_(True), User.role == Role.BOARD.value)
            .order_by(User.id)
        )
    )


def recipients(db: Session, item: HeadStartItem) -> list[User]:
    """Who an email goes to. The board is the only audience a head start may write to."""
    return _board(db) if item.audience == "board" else []


def send_email(db: Session, actor: Actor, item_id: int, *, subject: str, body: str) -> Done:
    """Send a proposed email to the board, with the words the board member approved and
    the head start's files attached."""
    actor.require(Perm.HEAD_STARTS)
    item = _item(db, item_id)
    if item.kind != "email":
        raise UseCaseError("Only an email can be sent.")
    if item.status != "proposed":
        raise UseCaseError("That email has already been sent or set aside.")
    subject, body = " ".join(subject.split())[:200], body.strip()[:20_000]
    if not subject or not body:
        raise UseCaseError("The email needs a subject and some words.")
    people = recipients(db, item)
    if not people:
        raise UseCaseError("There's nobody on the board to send it to.")
    files = [
        (sheet.filename(f.data), sheet.CONTENT_TYPE, sheet.build(f.data))
        for f in item.head_start.items
        if f.kind == "file" and f.status != "set_aside"
    ]
    sender = actor.user.full_name or actor.user.email
    for person in people:
        outbox.enqueue(
            db,
            to=person.email,
            subject=subject,
            template="head_start",
            kind="head_start",
            attachments=files,
            body=body,
            sender=sender,
        )
    item.subject, item.body = subject, body
    item.status, item.decided_by_id, item.decided_at = "sent", actor.user.id, utcnow()
    audit(
        db,
        "head_start.email_sent",
        actor=actor.user,
        target_type="head_start_item",
        target_id=item.id,
        ip=actor.ip,
        recipients=len(people),
        files=[name for name, _, _ in files],
    )
    db.commit()
    n = len(people)
    return Done(f"Sent to the board ({n} {'person' if n == 1 else 'people'}).", item)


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
    return Done("Set aside.", item)


def download(db: Session, actor: Actor, item_id: int) -> tuple[str, str, bytes]:
    """A file item, built now from its checked data: (filename, content type, bytes)."""
    actor.require(Perm.HEAD_STARTS)
    item = db.scalar(select(HeadStartItem).where(HeadStartItem.id == item_id))
    if item is None or item.kind != "file":
        raise NotFound("That file isn't there any more.")
    return sheet.filename(item.data), sheet.CONTENT_TYPE, sheet.build(item.data)
