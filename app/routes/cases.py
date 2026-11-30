"""Running a use case (app/usecases) from a form: who is acting, and the page it lands on."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import HTTPException, Request

from app.models import User
from app.usecases.base import Actor, Done, NotAllowed, NotFound, UseCaseError
from app.web import redirect


def actor(request: Request, user: User) -> Actor:
    return Actor(user, request.client.host if request.client else "")


def run(back: str, call: Callable[[], Done]):
    """Run a use case and land back on `back` with its message, or with what to fix."""
    try:
        done = call()
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    except UseCaseError as exc:
        return redirect(back, str(exc))
    return redirect(back, done.message)
