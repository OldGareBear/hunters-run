"""Skills: the code-backed work an automation tied to a duty can use.

A skill is fixed work with a fixed list of what it may propose (its packet), so the board
knows what it will get and Hunter can't be talked into anything else. The automation
decides when it runs, who its emails reach and how far it goes on its own; the board's
standing note in the automation's words steers the skill within that ("keep dues flat if
we can"). Numbers come from code, words from the model: a skill has the model read and
write, and its own code checks the figures, adds them up and builds the files.

These were the duty's "recipes" until duties and automations became one system. Each one
also says what an automation that uses it starts as (`suggested`), so a duty given a skill
gets the same behavior the recipe had: the budget waits for a board member's press, and
the newsletter starts itself on each due date and emails the duty's people.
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
    """What a skill made of one run: its packet's items (unsaved), and a line for people.
    `usage` holds what the model reported: model, input_tokens, output_tokens."""

    items: list = field(default_factory=list)
    summary: str = ""
    usage: list[dict] = field(default_factory=list)


class SkillFailed(Exception):
    """The skill couldn't prepare anything; the message is for the board. `usage` is
    what the model used before it failed, which is still spent."""

    def __init__(self, message: str, usage: list[dict] | None = None):
        super().__init__(message)
        self.usage = usage or []


@dataclass(frozen=True)
class Suggested:
    """How an automation that uses a skill starts out (the duty trigger, the dial, and
    who its emails reach); the board can change the trigger on the duty's page."""

    trigger: dict  # app/services/duty_triggers.py
    mode: str  # "ready" or "do"
    audience: str  # "board" or "duty"


@dataclass(frozen=True)
class Skill:
    key: str
    name: str  # what the duty's page calls it
    button: str  # the Run now button
    reads: str  # what Hunter reads, for the page
    proposes: str  # what Hunter proposes, for the page
    model: str  # "" uses HELPER_MODEL
    prepare: Callable[[Session, HeadStart, object], Proposed]
    suggested: Suggested
    # Builds on last time: it also reads the previous occurrence's files and what the
    # board kept of its packet (app/services/occurrences.py), as the budget does.
    reads_last: bool = False


def _budget(db, head_start, model) -> Proposed:
    from app.services.helpers import budget

    return budget.prepare(db, head_start, model)


def _newsletter(db, head_start, model) -> Proposed:
    from app.services.helpers import newsletter

    return newsletter.prepare(db, head_start, model)


SKILLS: dict[str, Skill] = {
    s.key: s
    for s in (
        Skill(
            key="budget",
            name="Draft next year's budget",
            button="Have Hunter draft the budget",
            reads=(
                "the latest budgets, the latest financial statement and the last year's "
                "minutes among the board's documents, the files the board added for this "
                "budget, and what the board sent last time"
            ),
            proposes=(
                "a draft budget spreadsheet in last year's layout, a cover email to the "
                "board for you to send, and the questions only the board can answer"
            ),
            model="",
            prepare=_budget,
            suggested=Suggested(trigger={"on": "run_now"}, mode="ready", audience="board"),
            reads_last=True,
        ),
        Skill(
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
                "duty's people"
            ),
            model="",
            prepare=_newsletter,
            suggested=Suggested(trigger={"on": "due", "days": 0}, mode="do", audience="duty"),
        ),
    )
}


def get(key: str) -> Skill | None:
    return SKILLS.get(key)


def choices() -> list[tuple[str, str]]:
    return [(s.key, s.name) for s in SKILLS.values()]
