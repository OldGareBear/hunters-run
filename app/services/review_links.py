"""Private links in the weekly review email: close an item without signing in.

Every item in the review is a calendar duty or a suggested duty (see
app/services/weekly_review.py). Under each one the email has a link that only works for
the person it was sent to, so a manager reading it on a phone can say "already done"
where they read it, including someone on the management notify list who has no account.

What a link may do:

- A calendar duty: mark that due date done, with an optional note.
- A suggested duty: mark it done (it goes on the calendar as a one-time duty, marked
  done), and, for people who keep the calendar (board, admins and management with an
  account), add it to the calendar or reject it.

How it's kept safe:

- A link is signed and names the community, the person's address, and the item. It
  stops working after LINK_DAYS, or once that address is no longer on the board, among
  the admins, in management or on the management notify list.
- Opening a link changes nothing: it shows a page with a button. Mail scanners that
  follow links (Outlook's Safe Links, for one) can't mark anything done.
- Every change is in the audit log with the address it came from, and can be undone on
  the Duties page.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import base_settings, get_settings
from app.models import Document, DocumentAccess, DutySuggestion, InboundEmail, User
from app.permissions import Perm, Role, has_perm
from app.tenancy import require_community

LINK_DAYS = 60
STAFF_ROLES = (Role.ADMIN.value, Role.BOARD.value, Role.MANAGEMENT.value)
DUTY, SUGGESTION = "duty", "suggestion"
DONE, ADD, REJECT = "done", "add", "reject"


class LinkError(ValueError):
    """The link can't be used: expired, altered, or for someone who's no longer staff."""


@dataclass(frozen=True)
class Link:
    email: str
    kind: str  # DUTY or SUGGESTION
    item_id: int
    due: date | None  # the due date, for a duty


@dataclass(frozen=True)
class Holder:
    """Whoever the link was sent to: an account, or a management notify address."""

    email: str
    role: str
    user: User | None = None


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(base_settings().secret_key, salt="review-item")


def make(email: str, kind: str, item_id: int, due: date | None = None) -> str:
    data = {
        "c": require_community(),
        "e": email.lower(),
        "k": kind,
        "i": item_id,
        "d": due.isoformat() if due else "",
    }
    return _signer().dumps(data)


def url(email: str, kind: str, item_id: int, due: date | None = None, *, do: str = "") -> str:
    base = get_settings().base_url.rstrip("/")
    link = f"{base}/review/items/{make(email, kind, item_id, due)}"
    return f"{link}?do={do}" if do else link


def read(token: str) -> Link:
    """What a link names. Raises LinkError."""
    try:
        data = _signer().loads(token, max_age=LINK_DAYS * 86400)
        if int(data["c"]) != require_community():
            raise LinkError("That link is for another association.")
        kind = str(data["k"])
        if kind not in (DUTY, SUGGESTION):
            raise LinkError("That link doesn't work.")
        due = date.fromisoformat(data["d"]) if data.get("d") else None
        return Link(str(data["e"]).lower(), kind, int(data["i"]), due)
    except LinkError:
        raise
    except (BadSignature, KeyError, TypeError, ValueError):
        raise LinkError(
            "That link has expired or doesn't work. The item is on the Duties page."
        ) from None


def holder(db: Session, email: str) -> Holder | None:
    """Who the address belongs to now, if they may still use the link."""
    user = db.scalar(select(User).where(func.lower(User.email) == email.lower()))
    if user is not None:
        if user.is_active and user.role in STAFF_ROLES:
            return Holder(email, user.role, user)
        return None
    if email.lower() in {e.lower() for e in get_settings().management_notify_list}:
        return Holder(email, Role.MANAGEMENT.value, None)
    return None


def choices(who: Holder, kind: str) -> tuple[str, ...]:
    """What this person may do with an item of this kind, the usual one first."""
    if kind == DUTY:
        return (DONE,)
    if who.user is not None and has_perm(who.user, Perm.DUTIES_MANAGE):
        return (DONE, ADD, REJECT)
    return (DONE,)


def may_see(db: Session, who: Holder, suggestion: DutySuggestion) -> bool:
    """Whether this person may see what a suggestion rests on."""
    from app.services import duty_suggestions

    if who.user is not None:
        return duty_suggestions.may_see(who.user, suggestion, db)
    # A notify address reads what management may read, and members' emails only.
    found = [suggestion.review_doc_id] if suggestion.review_doc_id else []
    for doc_id in [*(suggestion.doc_ids or []), *found]:
        doc = db.get(Document, doc_id)
        if doc is None or not db.scalar(
            select(DocumentAccess.document_id).where(
                DocumentAccess.document_id == doc_id,
                DocumentAccess.role == Role.MANAGEMENT.value,
            )
        ):
            return False
    for email_id in suggestion.email_ids or []:
        email = db.get(InboundEmail, email_id)
        if email is None or email.audience != "all" or not email.from_staff:
            return False
    return True
