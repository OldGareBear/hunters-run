"""Running a head start (one run of a duty automation): once, in the background.

A run is created waiting, by a board member's Run now or by its automation's trigger
(app/services/duty_automations.py), and handed to the background (the tasks function on
AWS) or left for the worker. `run` claims it, so it runs once however many workers see
it, checks the month's spend, has the skill prepare it and saves its packet. A head start
still waiting after a couple of minutes (the hand-off failed, or a trigger made it) is
run by the worker's next pass, and one stuck working (the process died) is marked failed
so the board can start it again.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import MODELS, get_settings
from app.db import utcnow
from app.models import ChatUsage, HeadStart
from app.services import chat_limits
from app.services import duty_automations as automations
from app.services.helpers import delivery, skills
from app.services.helpers.skills import SkillFailed

log = logging.getLogger(__name__)

PICK_UP_AFTER = timedelta(minutes=2)
GIVE_UP_AFTER = timedelta(minutes=20)
# A generous guess at a head start's cost before it runs, for the month's spend check:
# a full prompt and a full answer.
PROMPT_CHARS_PER_TOKEN = 3


def today() -> date:
    from app.services import duties

    return duties.local_today()


def model_for(skill_key: str) -> str:
    skill = skills.get(skill_key)
    return (skill.model if skill else "") or get_settings().helper_model


def price(model: str):
    """(input, output) dollars per million tokens: the model's, or the dearest known."""
    info = MODELS.get(model) or max(MODELS.values(), key=lambda m: m.output_per_mtok)
    return info.input_per_mtok, info.output_per_mtok


def cost_micros(model: str, input_tokens: int, output_tokens: int) -> int:
    pin, pout = price(model)
    return round(input_tokens * pin + output_tokens * pout)


def estimate_usd(model: str) -> float:
    s = get_settings()
    pin, pout = price(model)
    tokens_in = s.helper_max_chars / PROMPT_CHARS_PER_TOKEN + 3000
    return (tokens_in * pin + s.helper_max_tokens * pout) / 1_000_000


def usage_of(reply) -> dict:
    return {
        "model": reply.model,
        "input_tokens": reply.input_tokens,
        "output_tokens": reply.output_tokens,
    }


class AnthropicHelper:
    """One request whose answer is JSON in a schema, on the skill's model."""

    def __init__(self, timeout: float = 600.0) -> None:
        import anthropic

        s = get_settings()
        self.settings = s
        self.client = anthropic.Anthropic(
            api_key=s.anthropic_api_key or None,
            timeout=anthropic.Timeout(timeout, connect=5.0),
            max_retries=2 if timeout >= 60 else 0,
        )

    def ask(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        schema: dict,
        pdfs: list[bytes] | None = None,
        max_tokens: int | None = None,
        effort: str | None = None,
        think: bool | None = None,
        tools: list[dict] | None = None,
        run_tool=None,
        max_tool_calls: int = 6,
        reading: bool = False,
    ):
        """pdfs: PDF files the model reads before the prompt (scanned pages included).
        effort and think default to HELPER_EFFORT and HELPER_THINKING: this is work that
        reads and judges. tools: tools the model may call before it answers, each run by
        run_tool(name, input) -> text, at most max_tool_calls times in all. reading: the
        figures copied off a document, nothing to judge: no thinking, at ANTHROPIC_EFFORT."""
        import base64

        from app.rag.llm import _usage_tokens
        from app.services.weekly_review import ModelReply, ReviewFailed

        s = self.settings
        content: str | list = prompt
        if pdfs:
            content = [
                *[
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": base64.b64encode(pdf).decode(),
                        },
                    }
                    for pdf in pdfs
                ],
                {"type": "text", "text": prompt},
            ]
        messages: list[dict] = [{"role": "user", "content": content}]
        kwargs: dict = {
            "model": model,
            "max_tokens": max_tokens or s.helper_max_tokens,
            "system": system,
            "messages": messages,
            "output_config": {
                "effort": effort or (s.anthropic_effort if reading else s.helper_effort),
                "format": {"type": "json_schema", "schema": schema},
            },
        }
        info = MODELS.get(model)
        if think is None:
            think = s.anthropic_thinking if reading else s.helper_thinking
        thinks = think
        if thinks:
            kwargs["thinking"] = {"type": "adaptive"}
        elif info and info.thinking_off:
            kwargs["thinking"] = {"type": info.thinking_off}
        if tools and run_tool is not None:
            kwargs["tools"] = tools
        tokens = {"input_tokens": 0, "output_tokens": 0}
        calls = 0
        while True:
            # Streamed, so a long answer (a whole report's figures) isn't refused by the
            # SDK, which won't wait on one request that may take over 10 minutes.
            with self.client.messages.stream(**kwargs) as stream:
                msg = stream.get_final_message()
            used = _usage_tokens(getattr(msg, "usage", None))
            tokens = {k: tokens[k] + int(used.get(k) or 0) for k in tokens}
            if msg.stop_reason != "tool_use" or run_tool is None:
                break
            # Its thinking and calls go back as they came, then each call's result.
            messages.append({"role": "assistant", "content": msg.content})
            results = []
            for block in msg.content:
                if block.type != "tool_use":
                    continue
                calls += 1
                try:
                    out = run_tool(block.name, block.input)
                except Exception:  # noqa: BLE001 - a tool that fails tells the model so
                    log.exception("helper tool %s failed", block.name)
                    out = "That search failed; answer from what you have."
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": str(out)[:20_000]})  # fmt: skip
            messages.append({"role": "user", "content": results})
            if calls >= max_tool_calls:
                kwargs["tool_choice"] = {"type": "none"}  # enough searching: answer now
        if msg.stop_reason in ("refusal", "max_tokens"):
            raise ReviewFailed(f"the assistant stopped early ({msg.stop_reason})", **tokens)
        text = next((b.text for b in msg.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ReviewFailed("the assistant's answer wasn't valid", **tokens) from exc
        return ModelReply(data, model=msg.model, **tokens)


def get_model(timeout: float = 600.0):
    """The model, or None when the assistant is off (LLM_PROVIDER=offline). A web request
    passes a short `timeout`, since the page gives up at 30 seconds."""
    if get_settings().llm_provider != "anthropic":
        return None
    return AnthropicHelper(timeout)


def record_usage(db: Session, reply, model_name: str) -> int:
    """Log a reply's tokens and cost with the month's assistant usage; the cost back."""
    from app.models import ChatUsage

    model = getattr(reply, "model", "") or model_name
    tin = int(getattr(reply, "input_tokens", 0) or 0)
    tout = int(getattr(reply, "output_tokens", 0) or 0)
    cost = cost_micros(model, tin, tout)
    db.add(
        ChatUsage(user_id=None, model=model, input_tokens=tin, output_tokens=tout, cost_micros=cost)
    )
    return cost


def _record(db: Session, head_start: HeadStart, usage: list[dict]) -> None:
    for u in usage:
        model = u.get("model") or model_for(head_start.recipe)
        tokens_in, tokens_out = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
        cost = cost_micros(model, tokens_in, tokens_out)
        db.add(
            ChatUsage(
                user_id=None,
                model=model,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                cost_micros=cost,
            )
        )
        head_start.model = model
        head_start.cost_micros += cost


def _finish(db: Session, head_start: HeadStart, status: str, summary: str) -> HeadStart:
    head_start.status = status
    head_start.summary = summary
    head_start.finished_at = utcnow()
    if status == "ready":
        # The board works from the newest one for a due date.
        for older in db.scalars(
            select(HeadStart).where(
                HeadStart.duty_id == head_start.duty_id,
                HeadStart.due == head_start.due,
                HeadStart.id != head_start.id,
                HeadStart.status.in_(("ready", "failed")),
            )
        ):
            older.status = "replaced"
    db.commit()
    return head_start


def run(db: Session, head_start_id: int, *, model=None) -> HeadStart | None:
    """Prepare one waiting head start. None if it isn't waiting (another worker has it)."""
    from app.services.weekly_review import ReviewFailed

    claimed = db.execute(
        update(HeadStart)
        .where(HeadStart.id == head_start_id, HeadStart.status == "waiting")
        .values(status="working", started_at=utcnow())
    )
    db.commit()
    if claimed.rowcount != 1:
        return None
    head_start = db.get(HeadStart, head_start_id)
    skill = skills.get(head_start.recipe)
    if skill is None:
        return _finish(db, head_start, "failed", "That isn't something Hunter can prepare.")
    model = model or get_model()
    if model is None:
        return _finish(db, head_start, "failed", "Hunter is turned off here, so it can't help.")
    budget = get_settings().chat_monthly_budget_usd
    spent = chat_limits.month_spend_usd(db, today())
    if budget and spent + estimate_usd(model_for(head_start.recipe)) > budget:
        return _finish(
            db,
            head_start,
            "failed",
            "Hunter has used this month's budget, so it can't start this now.",
        )
    try:
        proposed = skill.prepare(db, head_start, model)
    except SkillFailed as exc:
        _record(db, head_start, exc.usage)
        return _finish(db, head_start, "failed", str(exc))
    except ReviewFailed as exc:
        _record(
            db,
            head_start,
            [
                {
                    "model": exc.model,
                    "input_tokens": exc.input_tokens,
                    "output_tokens": exc.output_tokens,
                }
            ],
        )
        return _finish(
            db,
            head_start,
            "failed",
            "Hunter couldn't finish this one. Start it again in a little while.",
        )
    except Exception as exc:
        db.rollback()
        log.warning("head start %s failed: %s", head_start_id, type(exc).__name__)
        head_start = db.get(HeadStart, head_start_id)
        return _finish(
            db,
            head_start,
            "failed",
            "Hunter couldn't be reached. Start it again in a little while.",
        )
    _record(db, head_start, proposed.usage)
    for item in proposed.items:
        head_start.items.append(item)
    summary = proposed.summary
    if automations.sends_itself(head_start.automation):
        db.flush()
        if not delivery.send_ready(db, head_start) and any(
            i.kind == "email" and i.audience == "duty" for i in head_start.items
        ):
            summary += " Nobody on this duty is a board member to email it to, so it waits here."
    return _finish(db, head_start, "ready", summary)


def pick_up(db: Session, now: datetime | None = None, *, model=None) -> int:
    """For the worker: run head starts whose hand-off seems lost, and fail any that were
    working so long the process must have died. Returns how many it ran."""
    now = now or utcnow()
    for stuck in db.scalars(
        select(HeadStart).where(
            HeadStart.status == "working", HeadStart.started_at < now - GIVE_UP_AFTER
        )
    ):
        _finish(db, stuck, "failed", "Hunter stopped partway. Start it again.")
    waiting = list(
        db.scalars(
            select(HeadStart.id).where(
                HeadStart.status == "waiting", HeadStart.created_at < now - PICK_UP_AFTER
            )
        )
    )
    ran = 0
    for hid in waiting:
        if run(db, hid, model=model) is not None:
            ran += 1
    return ran
