"""Setting up a new HOA: a few questions its first administrator answers, on the Setup page
or by talking it through with Hunter.

The answers tell us, and the board, what the portal should be connected to and who
should be on it. Nothing here connects, invites or sends anything by itself: each step
says where in the portal that's done. "Want us to do this for you?" emails whoever is in
SIGNUP_NOTIFY_EMAILS (the people who run this deployment) with the step and the answer,
and the reply goes straight to the administrator who asked.

Hunter's setup tools save answers in the person's words, and offer a help button under
Hunter's answer; a help request is sent only when the person presses it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import base_settings
from app.db import utcnow
from app.email.outbox import enqueue
from app.models import DocumentStoreRecord, SetupAnswer, SignupRequest, User
from app.permissions import Perm, has_perm
from app.tenancy import current_community_id

FINISHED = "finished"
MAX_ANSWER = 2000
MAX_HELP_OFFERS = 2


@dataclass(frozen=True)
class Step:
    key: str
    title: str
    question: str
    hint: str
    # Where in the portal the step is done, once it's answered.
    link: str = ""
    link_text: str = ""


STEPS = (
    Step(
        "documents",
        "Your documents",
        "Where does your HOA keep its documents today?",
        "Governing documents, rules, minutes, budgets. A shared drive, Dropbox, email "
        "attachments, a filing cabinet: anything counts.",
        "/documents",
        "Documents page",
    ),
    Step(
        "email",
        "Your HOA's email",
        "Does your HOA have its own email address?",
        "Until it does, the portal sends from ours. Replies to announcements can go to "
        "your address instead.",
    ),
    Step(
        "board",
        "Your board",
        "Who's on the board, and what does each person do?",
        "Names, offices and email addresses. You invite them from the People page.",
        "/admin/users",
        "People page",
    ),
    Step(
        "management",
        "Management",
        "Does a management company look after your HOA? Who's your contact there?",
        "Invite your contact from the People page with the Management role. Owners' "
        "questions to management, and everything else the portal sends management, go to "
        "the people with that role.",
        "/admin/users",
        "People page",
    ),
    Step(
        "homeowners",
        "Homeowners",
        "How many homes are there, and how do you reach homeowners today?",
        "An email list, a newsletter, a spreadsheet of addresses.",
        "/admin/users",
        "People page",
    ),
    Step(
        "budget",
        "Your budget",
        "Where's your adopted budget, and when does your fiscal year start?",
        "Add it on the Documents page. The portal drafts how to read it (which column is "
        "which year, what each line is, what's paid from reserves), and a board member "
        "checks and confirms it, so the monthly finance review reads it right every time.",
        "/reading-guides",
        "Reading guides page",
    ),
    Step(
        "amenities",
        "Shared spaces",
        "Which shared spaces do you have, and can people book them?",
        "A pool, clubhouse, courts. The booking rules can come later.",
        "/reservations",
        "Book page",
    ),
)
BY_KEY = {s.key: s for s in STEPS}
EVERYTHING = "all"  # a help request for the whole setup


def _clean(value: str, limit: int) -> str:
    return (value or "").strip()[:limit]


def answers(db: Session) -> dict[str, SetupAnswer]:
    return {a.key: a for a in db.scalars(select(SetupAnswer))}


def _row(db: Session, key: str) -> SetupAnswer:
    row = db.scalar(select(SetupAnswer).where(SetupAnswer.key == key))
    if row is None:
        row = SetupAnswer(key=key, answer="")
        db.add(row)
    return row


def save(db: Session, user: User, key: str, answer: str) -> SetupAnswer:
    if key not in BY_KEY:
        raise KeyError(key)
    row = _row(db, key)
    row.answer = _clean(answer, MAX_ANSWER)
    row.updated_by_id = user.id
    row.updated_at = utcnow()
    db.flush()
    return row


def is_finished(db: Session) -> bool:
    return db.scalar(select(SetupAnswer.id).where(SetupAnswer.key == FINISHED)) is not None


def finish(db: Session, user: User, done: bool = True) -> None:
    row = db.scalar(select(SetupAnswer).where(SetupAnswer.key == FINISHED))
    if done and row is None:
        db.add(SetupAnswer(key=FINISHED, answer="", updated_by_id=user.id))
    elif not done and row is not None:
        db.delete(row)
    db.flush()


def from_sign_up(db: Session) -> bool:
    """Whether this HOA started on the sign-up page (and so starts with setup)."""
    cid = current_community_id()
    return cid is not None and bool(
        db.scalar(select(SignupRequest.id).where(SignupRequest.community_id == cid))
    )


def needs_setup(db: Session, user: User) -> bool:
    """Show this person the setup nudge: an administrator of a signed-up HOA, not done."""
    return has_perm(user, Perm.SETUP_MANAGE) and from_sign_up(db) and not is_finished(db)


def portal_store(db: Session) -> DocumentStoreRecord | None:
    """The HOA's store with us, if it keeps documents here."""
    from app.stores.portal import KIND

    return db.scalar(
        select(DocumentStoreRecord)
        .where(DocumentStoreRecord.kind == KIND)
        .order_by(DocumentStoreRecord.id)
    )


def can_keep_with_us() -> bool:
    from app.stores.portal import storage_ready

    return storage_ready()


def keep_with_us(db: Session, user: User) -> DocumentStoreRecord:
    """Start the HOA's store with us, with its Board, Homeowners and Archive folders."""
    from app import stores
    from app.stores.portal import KIND

    record = portal_store(db)
    if record is not None:
        record.enabled = True
        return record
    record = DocumentStoreRecord(kind=KIND, name="Kept with us", config={}, secrets="")
    db.add(record)
    db.flush()
    record.config = stores.check(KIND, {}, {})
    stores.build(record)  # it can be built as saved
    have = answers(db).get("documents")
    if have is None or not have.answer:
        save(db, user, "documents", "We'll keep them here, in the portal.")
    db.flush()
    return record


def help_offered() -> bool:
    return bool(base_settings().signup_notify_emails.strip())


def request_help(db: Session, user: User, key: str, note: str = "") -> None:
    """Email the people who run this deployment, replying to the administrator."""
    if key != EVERYTHING and key not in BY_KEY:
        raise KeyError(key)
    to = base_settings().signup_notify_emails.strip()
    if not to:
        raise LookupError("no one to ask")
    have = answers(db)
    steps = STEPS if key == EVERYTHING else (BY_KEY[key],)
    now = utcnow()
    for step in steps:
        row = have.get(step.key) or _row(db, step.key)
        row.help_requested_at = now
    enqueue(
        db,
        to=to,
        reply_to=user.email,
        subject="Setup help: " + ("everything" if key == EVERYTHING else BY_KEY[key].title),
        template="setup_help",
        kind="setup_help",
        who=user,
        steps=[(s, have[s.key].answer if s.key in have else "") for s in steps],
        whole=key == EVERYTHING,
        note=_clean(note, MAX_ANSWER),
    )
    db.flush()


# --- Hunter ---------------------------------------------------------------------------

SETUP_WORDS = re.compile(r"\b(set ?up|setting up|onboard\w*|get(ting)? started)\b", re.I)

DEFINITIONS = [
    {
        "name": "save_setup_answer",
        "description": (
            "Save the person's answer to one setup question, in their words. Saving again "
            "replaces the earlier answer."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "step": {"type": "string", "description": "The step's id from the list."},
                "answer": {"type": "string", "description": "Their answer, in their words."},
            },
            "required": ["step", "answer"],
            "additionalProperties": False,
        },
    },
    {
        "name": "offer_setup_help",
        "description": (
            "When the person would like us to do a step for them, show a button under your "
            "answer that asks us. Nothing is sent unless they press it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "step": {
                    "type": "string",
                    "description": "The step's id from the list, or all for the whole setup.",
                },
            },
            "required": ["step"],
            "additionalProperties": False,
        },
    },
]

PROMPT = """

Setting up the portal: the person you're talking to is setting up this HOA's portal.
Walk them through these steps, one question at a time, starting with the first one that
has no answer. Steps (id: question; answer so far):
{steps}
- Once they've answered a step, save it with save_setup_answer in their own words, then
  ask the next question. Keep each message short.
- You can't connect services, invite people or send anything. When a step is answered,
  say where in the portal it's done, from the list, or that the Setup page has it.
- If they'd like us to do a step, or all of it, for them, use offer_setup_help: it shows
  a button, and nothing is sent unless they press it. Say that.
- When every step has an answer, tell them they can press Finish setup on the Setup page.
- Setup answers come from the person, not the documents, so they need no citation."""


def _str(value, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


class SetupTools:
    """Hunter's setup tools for one administrator's question."""

    definitions = DEFINITIONS

    def __init__(self, db: Session, user: User) -> None:
        self.db = db
        self.user = user
        self.proposals: list[dict] = []

    @classmethod
    def for_user(cls, db: Session, user: User) -> SetupTools | None:
        """None unless this person sets up the HOA and setup isn't finished."""
        if not has_perm(user, Perm.SETUP_MANAGE) or is_finished(db):
            return None
        return cls(db, user)

    @staticmethod
    def about_setup(text: str) -> bool:
        return bool(SETUP_WORDS.search(text or ""))

    def prompt(self) -> str:
        have = answers(self.db)
        lines = []
        for s in STEPS:
            answer = " ".join(have[s.key].answer.split())[:300] if s.key in have else ""
            where = f" Done on the {s.link_text}." if s.link_text else ""
            lines.append(f"- {s.key}: {s.question}{where} Answer so far: {answer or '(none)'}")
        extra = ""
        if can_keep_with_us():
            extra = (
                "\n- If they have nowhere to keep documents, they can keep them here with us:"
                " the Setup page's Keep them here button makes Board, Homeowners and Archive"
                " folders, and they add files from the Documents page."
            )
        return PROMPT.format(steps="\n".join(lines)) + extra

    def run(self, name: str, args: dict) -> tuple[str, bool]:
        step = _str(args.get("step"), 40)
        if name == "save_setup_answer":
            if step not in BY_KEY:
                return f"There's no setup step called {step!r}.", True
            answer = _str(args.get("answer"), MAX_ANSWER)
            if not answer:
                return "The answer is empty: ask the question again.", True
            save(self.db, self.user, step, answer)
            if not any(p["step"] == step for p in self.proposals if p["kind"] == "setup_saved"):
                self.proposals.append(
                    {"kind": "setup_saved", "step": step, "title": BY_KEY[step].title}
                )
            return "Saved.", False
        if name == "offer_setup_help":
            if step != EVERYTHING and step not in BY_KEY:
                return f"There's no setup step called {step!r}.", True
            if not help_offered():
                return "Help with setup isn't offered here. Don't offer it again.", True
            offers = [p for p in self.proposals if p["kind"] == "setup_help"]
            if len(offers) >= MAX_HELP_OFFERS or any(p["step"] == step for p in offers):
                return "A help button is already under your answer.", True
            title = "everything" if step == EVERYTHING else BY_KEY[step].title
            self.proposals.append({"kind": "setup_help", "step": step, "title": title})
            return "A button is under your answer. Nothing is sent unless they press it.", False
        return f"There's no tool called {name}.", True


class ToolSet:
    """Several sets of tools as one (Hunter's booking and setup tools together)."""

    def __init__(self, *parts) -> None:
        self.parts = [p for p in parts if p is not None]
        self.definitions = [d for p in self.parts for d in p.definitions]

    @property
    def proposals(self) -> list[dict]:
        return [x for p in self.parts for x in p.proposals]

    def prompt(self) -> str:
        return "".join(p.prompt() for p in self.parts)

    def run(self, name: str, args: dict) -> tuple[str, bool]:
        for p in self.parts:
            if any(d["name"] == name for d in p.definitions):
                return p.run(name, args)
        return f"There's no tool called {name}.", True


def combine(*parts):
    """One set of tools from those given, or None if there are none."""
    parts = [p for p in parts if p is not None]
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else ToolSet(*parts)
