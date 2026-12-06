"""Use cases for Hunter's head start on a duty: choose what Hunter prepares for it, start
one, ask for a change, and act on what it proposes (send the email to the board, set an
item aside, download the file).

Nothing here sends anything without a board member pressing the button for that item, and
nothing marks the duty done: that stays the board's own act on the Duties page.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import utcnow
from app.models import Duty, HeadStart, HeadStartItem, User
from app.permissions import Perm
from app.services import duties as duty_service
from app.services.helpers import delivery, recipes, runs, sheet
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
        return Done("Hunter won't prepare anything for this duty.", duty.id)
    return Done(f"Hunter can now prepare this: {recipes.get(recipe).name.lower()}.", duty.id)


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


def start(db: Session, actor: Actor, duty_id: int, *, change: str = "") -> Done:
    """Have Hunter prepare the duty's next open due date (an overdue one first). `change`
    is what the board wants different from the last one, read with the duty's note."""
    actor.require(Perm.HEAD_STARTS)
    duty = _duty(db, duty_id)
    recipe = recipes.get(duty.helper_recipe)
    if recipe is None:
        raise UseCaseError("Choose what Hunter should prepare for this duty first.")
    today = duty_service.local_today()
    due = runs.due_for(duty, recipe, today, duty_service.marked(db).get(duty.id))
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
    return Done(
        "Hunter is on it. This page shows what it prepares when it's done.", head_start.id
    )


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
    db.commit()
    n = len(people)
    who = "the board" if item.audience == "board" else ", ".join(map(delivery.name_of, people))
    return Done(f"Sent to {who} ({n} {'person' if n == 1 else 'people'}).", item.id)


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
