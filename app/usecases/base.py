"""What every use case shares: who is acting, what it returns, and the errors a caller
turns into a page, a JSON error or an MCP tool error.

The boundary has two rules, checked by tests/test_architecture.py:

- Nothing here knows about HTTP, HTML or a particular client.
- No database model crosses it. A use case works on the models inside and hands back an
  id, a plain value, or a frozen dataclass view (like `Person` below), so a page, a JSON
  API and an MCP tool all get the same thing, and none of them can change a row or load
  more of the database than the use case allowed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.models import User
from app.permissions import Perm, has_perm


class UseCaseError(Exception):
    """Something the person can fix. `message` says what, in plain words; `code` is a
    stable name a program can act on (an API's error field, an MCP tool error)."""

    code = "invalid"

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


class NotFound(UseCaseError):
    code = "not_found"


class NotAllowed(UseCaseError):
    code = "not_allowed"


@dataclass(frozen=True)
class Actor:
    """The person acting, and where the request came from (for the audit record)."""

    user: User
    ip: str = ""

    def require(self, perm: Perm) -> None:
        if not has_perm(self.user, perm):
            raise NotAllowed("You don't have permission to do that.")


@dataclass(frozen=True)
class Done:
    """A change a use case made: a message for the person, and the id of what it made or
    changed (None when there's nothing left to point at, as after a delete)."""

    message: str
    id: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.id, bool) or not isinstance(self.id, int | None):
            raise TypeError(f"Done.id is an id, not a {type(self.id).__name__}")


@dataclass(frozen=True)
class Person:
    """Someone named on a view: enough to show who, nothing more."""

    id: int
    full_name: str
    email: str

    @classmethod
    def of(cls, user: User | None) -> Person | None:
        if user is None:
            return None
        return cls(id=user.id, full_name=user.full_name or "", email=user.email)


def plain(value: Any) -> Any:
    """A copy of JSON-like data from a model (a dict or list column), so a view never
    shares a mutable object the session tracks."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    return value
