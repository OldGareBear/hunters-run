"""The built-in recipes: what Hunter can prepare for a duty.

A recipe is fixed work with a fixed list of what it may propose, so the board knows what
it will get and Hunter can't be talked into anything else; the board's note on the duty
steers it within that ("keep dues flat if we can"). More recipes come one at a time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.models import HeadStart


@dataclass
class Proposed:
    """What a recipe made of one head start: its items (unsaved), and a line for people.
    `usage` holds what the model reported: model, input_tokens, output_tokens."""

    items: list = field(default_factory=list)
    summary: str = ""
    usage: list[dict] = field(default_factory=list)


class RecipeFailed(Exception):
    """The recipe couldn't prepare anything; the message is for the board. `usage` is
    what the model used before it failed, which is still spent."""

    def __init__(self, message: str, usage: list[dict] | None = None):
        super().__init__(message)
        self.usage = usage or []


@dataclass(frozen=True)
class Recipe:
    key: str
    name: str  # what the duty's page calls it
    button: str  # the button that starts it
    reads: str  # what Hunter reads, for the page
    proposes: str  # what Hunter proposes, for the page
    model: str  # "" uses HELPER_MODEL
    prepare: Callable[[Session, HeadStart, object], Proposed]
    # Hunter starts it on its own on each due date (the worker's pass), rather than
    # waiting for a board member's press, and prepares that due date rather than the
    # next open one. See runs.start_due.
    starts_itself: bool = False
    # Its emails to the duty's own people go as soon as it's ready, with no press. Only
    # ever to the duty's board members and administrators (see delivery.py).
    sends_itself: bool = False


def _budget(db, head_start, model) -> Proposed:
    from app.services.helpers import budget

    return budget.prepare(db, head_start, model)


def _newsletter(db, head_start, model) -> Proposed:
    from app.services.helpers import newsletter

    return newsletter.prepare(db, head_start, model)


RECIPES: dict[str, Recipe] = {
    r.key: r
    for r in (
        Recipe(
            key="budget",
            name="Draft next year's budget",
            button="Have Hunter draft the budget",
            reads=(
                "the latest budgets, the latest financial statement and the last year's "
                "minutes among the board's documents"
            ),
            proposes=(
                "a draft budget spreadsheet in last year's layout, a cover email to the "
                "board for you to send, and the questions only the board can answer"
            ),
            model="",
            prepare=_budget,
        ),
        Recipe(
            key="newsletter",
            name="Write this month's newsletter",
            button="Have Hunter write it now",
            reads=(
                "the community calendar, documents and email from the last month or so, "
                "recent minutes, the board's duties and the notes Hunter tells everyone"
            ),
            proposes=(
                "the month's newsletter, named after this duty, as a page, with anything "
                "that might touch someone's privacy marked to check, and emails it to this "
                "duty's people. It starts on its own on each due date"
            ),
            model="",
            prepare=_newsletter,
            starts_itself=True,
            sends_itself=True,
        ),
    )
}


def get(key: str) -> Recipe | None:
    return RECIPES.get(key)


def choices() -> list[tuple[str, str]]:
    return [(r.key, r.name) for r in RECIPES.values()]
