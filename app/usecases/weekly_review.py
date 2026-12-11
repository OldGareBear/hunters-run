"""Use case for the weekly review: see what this week's review would send, and who to,
and optionally have a copy of each email sent to yourself.

It runs the review as the weekly run does, so the action items it finds in documents and
email are saved as suggested duties and get ids and links, as in a sent review. Nothing
goes to the people the review is for. The real review still sends once a week on its
own (app/services/weekly_review.py), so this never stands in for it or marks the week
as sent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.orm import Session

from app.audit import audit
from app.permissions import Perm
from app.services import weekly_review as svc
from app.usecases.base import Actor, UseCaseError

ROLES = ("board", "management", "admin")


@dataclass(frozen=True)
class ReviewItem:
    title: str
    action: str  # what to do
    why: str  # why it's theirs
    due: date | None
    hard_deadline: bool
    overdue: bool
    sources: tuple[str, ...]  # the documents and emails it rests on, by title
    duty_id: int | None  # a calendar duty, due on `due`: close it with mark_duty_done
    action_item_id: int | None  # an action item: close it with close_action_item


@dataclass(frozen=True)
class ReviewEmail:
    to: str
    name: str
    role: str
    subject: str
    items: tuple[ReviewItem, ...]  # empty when asked for counts only
    from_calendar: int  # how many todos come from the calendar
    inferred: int  # how many were inferred from minutes, documents and email


@dataclass(frozen=True)
class ReviewPreview:
    mode: str  # "model" (the assistant wrote it) or "plain"
    note: str  # why it's plain, if it is
    emails: tuple[ReviewEmail, ...]
    copies_sent_to: str  # the person's own address, when copies were emailed to them
    # The board meeting before next week's email ("Thursday, December 17 at 7 PM"), or
    # "" in a week without one. In a week with one, the board's emails say so and carry
    # a summary of owners' feedback on management.
    board_meeting: str = ""
    feedback_notes: int = 0  # notes on management that summary covers


def preview(
    db: Session,
    actor: Actor,
    *,
    role: str = "",
    email_me: bool = False,
    items: bool = True,
    now: datetime | None = None,
) -> ReviewPreview:
    """What this week's review would send now, to whom. `role` keeps only the emails to
    people with that role (board, management or admin). With `email_me`, the person gets
    a copy of each of those emails, and no one else gets anything. Without `items`, each
    email comes back with its counts only: what it says stays in the email, for an app
    that shouldn't read it."""
    actor.require(Perm.WEEKLY_REVIEW)
    if role and role not in ROLES:
        raise UseCaseError("Role is board, management or admin.")
    p = svc.plan(db, now=now, save=True)
    if role:
        p.digests = [(person, acts) for person, acts in p.digests if person.role == role]
    copies_to = ""
    if email_me:
        svc.send_copies(db, p, svc.reader_for(actor.user))
        copies_to = actor.user.email
    audit(db, "weekly_review.previewed", actor=actor.user, ip=actor.ip, mode=p.mode,
          role=role, emails=len(p.digests), copies_to=copies_to)  # fmt: skip
    db.commit()
    return ReviewPreview(
        mode=p.mode,
        note=p.note,
        emails=tuple(
            ReviewEmail(
                to=person.email,
                name=person.name,
                role=person.role,
                subject=svc.subject_for(p, person, acts),
                from_calendar=sum(1 for a in acts if svc.from_calendar(a)),
                inferred=sum(1 for a in acts if not svc.from_calendar(a)),
                items=tuple(
                    ReviewItem(
                        title=a.title,
                        action=a.action,
                        why=a.why,
                        due=a.due,
                        hard_deadline=a.hard,
                        overdue=a.overdue,
                        sources=tuple(svc.source_titles(p, a)),
                        duty_id=a.duty_id if a.due is not None else None,
                        action_item_id=a.suggestion_id,
                    )
                    for a in acts
                )
                if items
                else (),
            )
            for person, acts in p.digests
        ),
        copies_sent_to=copies_to,
        board_meeting=svc.meeting_view(p.meeting)["when"] if p.meeting else "",
        feedback_notes=p.feedback.total if p.feedback else 0,
    )
