"""The approval step on an automation: whether a board member says yes before it sends.

It's part of the card, set by the automation's own words, like "send without asking",
"always ask a board member first" or "ask for the first 5". When the words say nothing,
the first AUTOMATIONS_FIRST_APPROVALS sends wait for a yes, then it sends on its own.

It covers what goes to management: a mail automation's forwards, and a scheduled one's
emails to management. A scheduled email to the board itself never waits.

The words decide it, but only in words they actually wrote: the assistant copies the
phrase that sets it, and a phrase that isn't in what they wrote counts for nothing, so a
misreading falls back to the safe default. Only a board member may take the step away or
ask fewer times than the default (app/usecases/automations.py), since the step is the
board's check on what goes out in the community's name.

Pure rules on plain values and rows; no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.config import get_settings

FIRST, ALWAYS, NEVER = "first", "always", "none"
MODES = (FIRST, ALWAYS, NEVER)
MAX_COUNT = 20

# What the assistant fills in, inside the card it returns.
SCHEMA = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["unsaid", FIRST, ALWAYS, NEVER]},
        "count": {"type": "integer"},
        "words": {"type": "string"},
    },
    "required": ["mode", "count", "words"],
    "additionalProperties": False,
}

INSTRUCTIONS = """- approval: whether a board member must say yes before it sends to management \
(a forward, or a scheduled email to management). mode "unsaid" if they didn't mention it; \
"none" if they say to send without asking or without approval; "always" if every send \
should wait for a yes; "first" with count if they say how many of the first sends need a \
yes. count is that number (0 unless mode is "first"). words is the phrase they wrote that \
says it, copied exactly; empty when unsaid."""


@dataclass(frozen=True)
class Approval:
    mode: str
    count: int = 0  # for FIRST: how many of the first sends wait

    @property
    def starts_with(self) -> int:
        """How many sends wait for a yes, counted down as they're approved."""
        return self.count if self.mode == FIRST else 0


def default() -> Approval:
    n = get_settings().automations_first_approvals
    return Approval(FIRST, n) if n > 0 else Approval(NEVER)


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[\"'“”‘’]", "", text or "").lower().split())


def read(data: dict | None, wrote: str) -> Approval:
    """The approval step from the assistant's reading, checked against what was written."""
    data = data if isinstance(data, dict) else {}
    mode = str(data.get("mode", ""))
    words = _plain(str(data.get("words", "")))
    if mode not in MODES or len(words) < 3 or words not in _plain(wrote):
        return default()  # not said, or not in their own words: the safe default
    if mode != FIRST:
        return Approval(mode)
    try:
        count = int(data.get("count", 0))
    except (TypeError, ValueError):
        return default()
    if count <= 0:
        return Approval(NEVER)
    return Approval(FIRST, min(count, MAX_COUNT))


def of(row) -> Approval:
    """A saved automation's approval step."""
    mode = getattr(row, "approval", "") or FIRST
    if mode not in MODES:
        mode = FIRST
    return Approval(mode, int(getattr(row, "approval_count", 0) or 0) if mode == FIRST else 0)


def apply(row, approval: Approval) -> None:
    """Set it on a row. The count starts over only when the setting itself changes, so
    rewording an automation doesn't ask the board again for sends it already approved."""
    if of(row) == approval and getattr(row, "approval", None):
        return
    row.approval = approval.mode
    row.approval_count = approval.count
    row.approvals_left = approval.starts_with


def lowers_board_check(approval: Approval) -> bool:
    """Whether it asks the board less than the default does: only the board may."""
    base = default()
    if approval.mode == NEVER:
        return base.mode != NEVER
    if approval.mode == FIRST and base.mode == FIRST:
        return approval.count < base.count
    return False


def needs_yes(row) -> bool:
    """Whether the next send waits for a board member's yes."""
    a = of(row)
    if a.mode == ALWAYS:
        return True
    if a.mode == NEVER:
        return False
    return (row.approvals_left or 0) > 0


def after_yes(row) -> None:
    """A board member said yes: count it toward the first approvals."""
    if of(row).mode == FIRST:
        row.approvals_left = max(0, (row.approvals_left or 0) - 1)


def describe(row, noun: str = "forward") -> str:
    """The card's approval line, in plain words. noun is "forward" or "email to management"."""
    a = of(row)
    plural = noun.replace("email", "emails", 1) if noun.startswith("email") else noun + "s"
    if a.mode == ALWAYS:
        return f"Every {noun} waits for a board member's yes."
    if a.mode == NEVER:
        return "It sends on its own, without asking a board member."
    left = row.approvals_left or 0
    if left > 0:
        what = noun if left == 1 else plural
        wait = "waits" if left == 1 else "wait"
        return f"The next {left} {what} {wait} for a board member's yes, then it sends on its own."
    return f"It sends on its own now. A board member approved its first {a.count}."


def in_email(row, noun: str = "forward") -> str:
    """The same, for the email that asks a board member to approve one."""
    a = of(row)
    plural = noun.replace("email", "emails", 1) if noun.startswith("email") else noun + "s"
    if a.mode == ALWAYS:
        return f"Every {noun} it sends waits for a board member's yes."
    left = row.approvals_left or 0
    return (
        f"Its first {plural} wait for a board member's yes ({left} still to approve, then it "
        "sends on its own)."
    )
