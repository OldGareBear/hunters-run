"""What every use case shares: who is acting, and the errors a caller turns into a page."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.models import User
from app.permissions import Perm, has_perm


class UseCaseError(Exception):
    """Something the person can fix: the message says what, in plain words."""


class NotFound(UseCaseError):
    pass


class NotAllowed(UseCaseError):
    pass


@dataclass(frozen=True)
class Actor:
    """The person acting, and where the request came from (for the audit record)."""

    user: User
    ip: str = ""

    def require(self, perm: Perm) -> None:
        if not has_perm(self.user, perm):
            raise NotAllowed("You don't have permission to do that.")


@dataclass
class Done:
    """A use case's result: a message for the person, and what it changed."""

    message: str
    value: Any = None
