"""Roles and the permission policy. This is the single source of truth for who may do what.

Document *visibility* is per document (a set of roles), and is enforced in
`can_view_document` and, for the chatbot, inside the retrieval SQL itself.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from app.models import Document, User


class Role(StrEnum):
    ADMIN = "admin"
    BOARD = "board"
    MANAGEMENT = "management"
    HOMEOWNER = "homeowner"

    @property
    def label(self) -> str:
        return {
            Role.ADMIN: "Administrator",
            Role.BOARD: "Board member",
            Role.MANAGEMENT: "Management",
            Role.HOMEOWNER: "Homeowner",
        }[self]


ALL_ROLES: tuple[Role, ...] = (Role.ADMIN, Role.BOARD, Role.MANAGEMENT, Role.HOMEOWNER)
# Roles a document can be shared with. Admins always see every document.
SHAREABLE_ROLES: tuple[Role, ...] = (Role.BOARD, Role.MANAGEMENT, Role.HOMEOWNER)

VISIBILITY_PRESETS: dict[str, tuple[Role, ...]] = {
    "everyone": (Role.BOARD, Role.MANAGEMENT, Role.HOMEOWNER),
    "board_management": (Role.BOARD, Role.MANAGEMENT),
    "board_only": (Role.BOARD,),
    "management_only": (Role.MANAGEMENT,),
}


class Perm(StrEnum):
    CHAT = "chat"
    DOCS_UPLOAD = "docs.upload"
    DOCS_MANAGE = "docs.manage"  # edit visibility / delete docs the user can see
    USERS_VIEW = "users.view"
    USERS_INVITE_ANY = "users.invite_any"
    USERS_INVITE_HOMEOWNER = "users.invite_homeowner"
    USERS_MANAGE = "users.manage"  # change roles, deactivate
    BLASTS_SEND = "blasts.send"
    ASK_MANAGEMENT = "management.ask"  # email a question to the management company
    AUDIT_VIEW = "audit.view"
    DUTIES_MANAGE = "duties.manage"  # the calendar of recurring duties
    # See what the weekly review would send and what it sent (admins only: it shows
    # board-only and management-only material side by side).
    WEEKLY_REVIEW = "weekly_review.view"
    # Share a board email thread with residents (through Hunter and the Documents page),
    # make it board-only again, or take it out of Hunter. There is no page that lists the
    # board's email: it's read behind the scenes, by Hunter, automations and the weekly
    # email, so nobody is pulled into watching an inbox.
    BOARD_EMAIL_SHARE = "board_email.share"
    RESERVATIONS_BOOK = "reservations.book"
    # Approve and decline requests, cancel anyone's booking, block time, see who booked.
    RESERVATIONS_MANAGE = "reservations.manage"
    # Add amenities and set their booking rules (the board decides these).
    AMENITIES_CONFIGURE = "amenities.configure"
    # Fill in the HOA's online forms (an architectural review request, say).
    FORMS_FILL = "forms.fill"
    # Build forms, choose who gets submissions, and read every submission.
    FORMS_MANAGE = "forms.manage"
    # Add, change and call off events on the community calendar (everyone sees it).
    EVENTS_MANAGE = "events.manage"
    # Write the notes Hunter reads with every question (who's filling in, and so on).
    HUNTER_NOTES_MANAGE = "hunter_notes.manage"
    # Answer a new HOA's setup questions and ask us to do a step (administrators).
    SETUP_MANAGE = "setup.manage"
    # Have Hunter prepare a duty for the board, and send or set aside what it prepared.
    # Board only: what Hunter reads and writes for it is board material.
    HEAD_STARTS = "head_starts"
    # Put a question to the owners as an anonymous poll, and close one early.
    POLLS_CREATE = "polls.create"
    # See the board's own meetings, connect the board's calendar, and see the note sent
    # before each meeting. Board only: its meetings and the note are board material.
    BOARD_CALENDAR = "board_calendar"
    # Vote in a poll (owners: homeowners and the board). Everyone signed in can see
    # polls, and the results once a poll closes.
    POLLS_VOTE = "polls.vote"
    # Tell the board how management handled a request (owners). Management never sees it.
    MANAGEMENT_FEEDBACK_GIVE = "management_feedback.give"
    # Read what owners wrote about management (the board, as part of its oversight).
    MANAGEMENT_FEEDBACK_READ = "management_feedback.read"
    # Write automations in plain words and see what they did (board and management; an
    # automation management writes may reach only management, which today is all of them).
    AUTOMATIONS_MANAGE = "automations.manage"
    # Approve an automation's first forwards (the board).
    AUTOMATIONS_APPROVE = "automations.approve"
    # Open the reports automations keep, and decide their findings: only a report's own
    # owner and editors, which app/services/reports.py checks (board and management).
    REPORTS = "reports"
    # Draft, check and confirm how the portal reads the HOA's budget and the manager's
    # reports (reading guides). Board only: they're the board's books.
    READING_GUIDES = "reading_guides"


POLICY: dict[Role, frozenset[Perm]] = {
    Role.ADMIN: frozenset(Perm),
    Role.BOARD: frozenset(
        {
            Perm.CHAT,
            Perm.DOCS_UPLOAD,
            Perm.DOCS_MANAGE,
            Perm.USERS_VIEW,
            Perm.USERS_INVITE_HOMEOWNER,
            Perm.BLASTS_SEND,
            Perm.AUDIT_VIEW,
            Perm.ASK_MANAGEMENT,  # board members are homeowners too
            Perm.DUTIES_MANAGE,
            Perm.BOARD_EMAIL_SHARE,
            Perm.RESERVATIONS_BOOK,
            Perm.AMENITIES_CONFIGURE,
            Perm.FORMS_FILL,
            Perm.FORMS_MANAGE,
            Perm.EVENTS_MANAGE,
            Perm.HUNTER_NOTES_MANAGE,
            Perm.HEAD_STARTS,
            Perm.POLLS_CREATE,
            Perm.POLLS_VOTE,  # board members are homeowners too
            Perm.BOARD_CALENDAR,
            Perm.MANAGEMENT_FEEDBACK_READ,
            Perm.AUTOMATIONS_MANAGE,
            Perm.AUTOMATIONS_APPROVE,
            Perm.REPORTS,
            Perm.READING_GUIDES,
        }
    ),
    Role.MANAGEMENT: frozenset(
        {
            Perm.CHAT,
            Perm.DOCS_UPLOAD,
            Perm.DOCS_MANAGE,
            Perm.USERS_VIEW,
            Perm.USERS_INVITE_HOMEOWNER,
            Perm.RESERVATIONS_MANAGE,
            Perm.DUTIES_MANAGE,
            Perm.EVENTS_MANAGE,
            Perm.HUNTER_NOTES_MANAGE,
            Perm.AUTOMATIONS_MANAGE,
            Perm.REPORTS,
        }
    ),
    Role.HOMEOWNER: frozenset(
        {
            Perm.CHAT,
            Perm.ASK_MANAGEMENT,
            Perm.RESERVATIONS_BOOK,
            Perm.FORMS_FILL,
            Perm.POLLS_VOTE,
            Perm.MANAGEMENT_FEEDBACK_GIVE,
        }
    ),
}


def has_perm(user: User | None, perm: Perm) -> bool:
    if user is None or not user.is_active:
        return False
    return perm in POLICY.get(Role(user.role), frozenset())


def roles_user_may_invite(user: User) -> list[Role]:
    if has_perm(user, Perm.USERS_INVITE_ANY):
        return list(ALL_ROLES)
    if has_perm(user, Perm.USERS_INVITE_HOMEOWNER):
        return [Role.HOMEOWNER]
    return []


def visible_roles_for(user: User) -> list[str] | None:
    """Roles whose documents this user may read; None means 'all' (admins)."""
    if Role(user.role) == Role.ADMIN:
        return None
    return [user.role]


def can_view_document(user: User | None, doc: Document) -> bool:
    if user is None or not user.is_active or doc.deleted_at is not None:
        return False
    if Role(user.role) == Role.ADMIN:
        return True
    return user.role in doc.role_names


def can_manage_document(user: User | None, doc: Document) -> bool:
    return has_perm(user, Perm.DOCS_MANAGE) and can_view_document(user, doc)
