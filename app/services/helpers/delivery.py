"""Who a head start's email goes to, and sending it.

An email item names its audience: "board" (every active board member) or "duty" (the
duty's own people: the board members and administrators its owners name, by email
address or as the "board" or "admin" role). Nobody else is ever an audience, because what
Hunter prepares may rest on board material. A recipe that sends itself (the newsletter)
has its "duty" emails go as soon as it's ready; any other email waits for a board member
to press Send (app/usecases/head_starts.py).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import utcnow
from app.email import outbox
from app.models import HeadStart, HeadStartItem, User
from app.permissions import Role
from app.services.helpers import sheet

ALLOWED = (Role.BOARD.value, Role.ADMIN.value)


def _active(db: Session, roles: tuple[str, ...]) -> list[User]:
    return list(
        db.scalars(
            select(User).where(User.is_active.is_(True), User.role.in_(roles)).order_by(User.id)
        )
    )


def duty_people(db: Session, owners: list[str]) -> list[User]:
    """The board members and administrators a duty's owners name (by email address, as
    the board or admin group, or by the board office they hold), in the portal's order."""
    from app.services.offices import PREFIX

    wanted = {o.strip().lower() for o in owners or []}
    offices = {o[len(PREFIX) :] for o in wanted if o.startswith(PREFIX)}
    return [
        u
        for u in _active(db, ALLOWED)
        if u.email.lower() in wanted or u.role in wanted or offices & set(u.offices or [])
    ]


def recipients(db: Session, item: HeadStartItem) -> list[User]:
    if item.audience == "board":
        return _active(db, (Role.BOARD.value,))
    if item.audience == "duty":
        return duty_people(db, item.head_start.duty.owners)
    return []


def name_of(user: User) -> str:
    return user.full_name or user.email


def _page(item: HeadStartItem) -> HeadStartItem | None:
    return next((i for i in item.head_start.items if i.kind == "page"), None)


def send(
    db: Session,
    item: HeadStartItem,
    *,
    subject: str,
    body: str,
    sender: str,
    by: User | None,
    ip: str = "",
) -> list[User]:
    """Queue the email to its audience and mark it sent. The caller commits."""
    people = recipients(db, item)
    files = [
        (sheet.filename(f.data), sheet.CONTENT_TYPE, sheet.build(f.data))
        for f in item.head_start.items
        if f.kind == "file" and f.status != "set_aside"
    ]
    template = (item.data or {}).get("template") or "head_start"
    page = _page(item)
    extra = {}
    if template == "newsletter" and page is not None:
        base = f"/duties/head-start/items/{page.id}"
        extra = {"issue": page.data, "page_path": f"{base}/page", "print_path": f"{base}/print"}
    for person in people:
        outbox.enqueue(
            db,
            to=person.email,
            subject=subject,
            template=template,
            kind="head_start",
            attachments=files,
            body=body,
            sender=sender,
            **extra,
        )
    item.subject, item.body = subject, body
    item.status, item.decided_at = "sent", utcnow()
    item.decided_by_id = by.id if by else None
    item.data = {**(item.data or {}), "sent_to": [name_of(p) for p in people]}
    audit(
        db,
        "head_start.email_sent",
        actor=by,
        target_type="head_start_item",
        target_id=item.id,
        ip=ip,
        recipients=len(people),
        automatic=by is None,
        files=[name for name, _, _ in files],
    )
    return people


def send_ready(db: Session, head_start: HeadStart) -> int:
    """For a recipe that sends itself: send its proposed emails to the duty's people now.
    An email with nobody to go to stays proposed, for a board member to send or set aside."""
    sent = 0
    for item in head_start.items:
        if item.kind != "email" or item.status != "proposed" or item.audience != "duty":
            continue
        if not recipients(db, item):
            continue
        send(db, item, subject=item.subject, body=item.body, sender="Hunter", by=None)
        sent += 1
    return sent
