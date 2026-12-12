"""The chatbot flow: retrieve permitted sources, ask the model, store the turn."""

from __future__ import annotations

import logging
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import ChatMessage, Conversation, User
from app.rag.llm import NO_SOURCES_ANSWER, AnswerTookTooLong, get_llm
from app.rag.retrieval import Source, retrieve
from app.services import chat_limits, hunter_notes
from app.services.booking_tools import BookingTools
from app.services.setup import SetupTools, combine

log = logging.getLogger(__name__)

ERROR_ANSWER = (
    "Sorry, Hunter couldn't answer just now. Please try again in a minute, "
    "or escalate your question to management."
)
_MARK = re.compile(r"\[\[src:(\d+)\]\]")


def _history(conv: Conversation, turns: int) -> list[dict]:
    """Prior turns as plain text (no document blocks or citations are replayed)."""
    msgs = [m for m in conv.messages if m.role in ("user", "assistant")][-turns * 2 :]
    while msgs and msgs[0].role != "user":
        msgs = msgs[1:]
    out: list[dict] = []
    for m in msgs:
        text = re.sub(r"\[\d+\]", "", m.content).strip() or "(no answer)"
        if out and out[-1]["role"] == m.role:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": m.role, "content": text})
    if out and out[-1]["role"] == "user":  # e.g. a turn whose answer failed to save
        out.pop()
    return out


def _render(answer_text: str, sources: list[Source], cited_quotes: dict[int, str]):
    """Replace [[src:i]] markers with [n], numbering sources in first-cited order."""
    numbering: dict[int, int] = {}

    def sub(m: re.Match) -> str:
        idx = int(m.group(1))
        if idx >= len(sources):
            return ""
        n = numbering.setdefault(idx, len(numbering) + 1)
        return f"[{n}]"

    text = _MARK.sub(sub, answer_text)
    text = re.sub(r"(\[\d+\])(\1)+", r"\1", text)  # collapse repeats like [1][1]
    citations = [
        {
            "n": n,
            "document_id": sources[idx].document_id,
            "title": sources[idx].title,
            "page": sources[idx].page,
            "quote": (cited_quotes.get(idx) or "")[:500],
        }
        for idx, n in sorted(numbering.items(), key=lambda kv: kv[1])
    ]
    return text, citations


def recent(db: Session, user: User, limit: int = 30) -> list[Conversation]:
    """This person's own conversations with Hunter, the latest first."""
    return list(
        db.scalars(
            select(Conversation)
            .where(Conversation.user_id == user.id)
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            .limit(limit)
        )
    )


def title_from(question: str) -> str:
    q = " ".join(question.split())
    return (q[:77] + "...") if len(q) > 80 else q


class LimitReached(Exception):
    pass


def ask(
    db: Session, user: User, conv: Conversation, question: str, *, with_tools: bool = True
) -> ChatMessage:
    """Answer a question. Raises LimitReached (saving nothing) if a usage limit is hit.

    Without tools, Hunter only answers: it offers no booking or setup step, whose buttons
    work only on the website (an app asking through the MCP has its own tools for those)."""
    s = get_settings()
    reason = chat_limits.status(db, user).blocked_reason
    if reason:
        raise LimitReached(reason)
    question = question.strip()[:4000]
    history = _history(conv, s.rag_history_turns)
    db.add(ChatMessage(conversation_id=conv.id, role="user", content=question))
    if conv.title == "New conversation":
        conv.title = title_from(question)
    conv.updated_at = utcnow()

    # The search rewrite reads the history, so "and guests?" is searched as a whole question.
    sources = retrieve(db, user, question, history=history)
    if not sources and history:
        # Without the rewrite, short follow-ups rarely match on their own; search again
        # with the previous question for context. Still filtered by the user's role.
        previous = next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
        if previous:
            sources = retrieve(db, user, f"{previous}\n{question}", rewrite=False)
    # Someone who can book can also ask about open times, which no document answers.
    tools = BookingTools.for_user(db, user) if with_tools else None
    if not sources and tools is not None:
        recent = " ".join(m["content"] for m in history[-2:] if m["role"] == "user")
        if not tools.about_bookings(f"{recent} {question}"):
            tools = None
    # An administrator setting up a new HOA can talk it through with Hunter, who saves
    # their answers. Only in a conversation about setup, so ordinary questions stay as they are.
    setup = SetupTools.for_user(db, user) if with_tools else None
    if setup is not None:
        asked = " ".join(m.content for m in conv.messages if m.role == "user")
        if not setup.about_setup(f"{asked} {question}"):
            setup = None
    tools = combine(tools, setup)
    # The board's notes can answer what no document does yet (who's filling in).
    notes = hunter_notes.prompt(hunter_notes.for_user(db, user))
    if not sources and tools is None and not notes:
        reply = ChatMessage(
            conversation_id=conv.id,
            role="assistant",
            content=NO_SOURCES_ANSWER,
            answered=False,
        )
        db.add(reply)
        chat_limits.record(db, user)
        db.commit()
        return reply

    try:
        # What the board and management marked done, so Hunter doesn't call an item in
        # the documents open when it was handled.
        if sources:
            notes += hunter_notes.finished_prompt(db, user)
        result = get_llm().answer(
            question=question, history=history, sources=sources, tools=tools, notes=notes
        )
    except AnswerTookTooLong as slow:
        # Billed even though nobody saw it, so it counts like an answer: otherwise slow
        # answers could be repeated without limit past the budget.
        reply = ChatMessage(
            conversation_id=conv.id, role="assistant", content=ERROR_ANSWER, answered=False
        )
        db.add(reply)
        chat_limits.record(
            db,
            user,
            model=slow.model,
            input_tokens=slow.input_tokens,
            output_tokens=slow.output_tokens,
        )
        db.commit()
        return reply
    except Exception:
        log.exception("LLM call failed")
        reply = ChatMessage(
            conversation_id=conv.id, role="assistant", content=ERROR_ANSWER, answered=False
        )
        db.add(reply)
        db.commit()  # not counted: an outage shouldn't use up people's questions
        return reply

    quotes: dict[int, str] = {}
    for c in result.citations:
        quotes.setdefault(c.source_index, c.cited_text)
    text, citations = _render(result.text, sources, quotes)
    actions = [] if result.refused or tools is None else list(tools.proposals)
    reply = ChatMessage(
        conversation_id=conv.id,
        role="assistant",
        content=text,
        citations=citations,
        actions=actions,
        answered=bool(citations or actions) and not result.refused,
        model=result.model,
    )
    db.add(reply)
    chat_limits.record(
        db,
        user,
        model=result.model,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
    db.commit()
    return reply
