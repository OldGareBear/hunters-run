"""Running a head start: once, in the background, after a board member starts it.

The web request saves it as waiting and hands it to the background (the tasks function
on AWS). `run` claims it, so it runs once however many workers see it, checks the month's
spend, has the recipe prepare it and saves the items. A head start still waiting after a
couple of minutes (the hand-off failed) is run by the worker's next pass, and one stuck
working (the process died) is marked failed so the board can start it again.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.audit import audit
from app.config import MODELS, get_settings
from app.db import utcnow
from app.models import ChatUsage, Duty, HeadStart
from app.services import chat_limits
from app.services.helpers import delivery, recipes
from app.services.helpers.recipes import Recipe, RecipeFailed

log = logging.getLogger(__name__)

PICK_UP_AFTER = timedelta(minutes=2)
# How far back a recipe that starts itself still prepares a due date it missed (the
# worker was down, or the duty was just added: a newsletter added on the 6th still
# writes that month's issue).
CATCH_UP = timedelta(days=10)
GIVE_UP_AFTER = timedelta(minutes=20)
# A generous guess at a head start's cost before it runs, for the month's spend check:
# a full prompt and a full answer.
PROMPT_CHARS_PER_TOKEN = 3


def today() -> date:
    from app.services import duties

    return duties.local_today()


def due_for(duty: Duty, recipe: Recipe | None, today: date, done: dict | None) -> date | None:
    """The due date a head start prepares. A recipe that starts itself prepares the latest
    due date that has come (within CATCH_UP) and isn't marked done; otherwise, and for
    every other recipe, the duty's next open due date (an overdue one first)."""
    from app.services import duties

    done = done or {}
    if recipe is not None and recipe.starts_itself:
        came = [d for d in duties.occurrences(duty, today - CATCH_UP, today) if d not in done]
        if came:
            return came[-1]
    return duties.next_due(duty, today, done)


def start_due(db: Session, on: date | None = None) -> list[int]:
    """For the worker: start a head start for each duty whose recipe starts itself and
    whose due date has come, once per due date (one the board started, or that failed,
    isn't started again: the board can press the button). Returns the new ones' ids."""
    from app.services import duties

    on = on or today()
    marked = duties.marked(db)
    started = []
    for duty in db.scalars(select(Duty).where(Duty.helper_recipe != "").order_by(Duty.id)):
        recipe = recipes.get(duty.helper_recipe)
        if recipe is None or not recipe.starts_itself:
            continue
        came = list(duties.occurrences(duty, on - CATCH_UP, on))
        due = came[-1] if came else None
        if due is None or due in marked.get(duty.id, {}):
            continue
        if db.scalar(
            select(HeadStart.id).where(HeadStart.duty_id == duty.id, HeadStart.due == due)
        ):
            continue
        head_start = HeadStart(
            duty_id=duty.id, due=due, recipe=recipe.key, note=duty.helper_note.strip()
        )
        db.add(head_start)
        db.flush()
        audit(
            db,
            "head_start.started",
            target_type="duty",
            target_id=duty.id,
            head_start=head_start.id,
            recipe=recipe.key,
            due=due.isoformat(),
            automatic=True,
        )
        started.append(head_start.id)
    db.commit()
    return started


def model_for(recipe_key: str) -> str:
    recipe = recipes.get(recipe_key)
    return (recipe.model if recipe else "") or get_settings().helper_model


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
    """One request whose answer is JSON in a schema, on the recipe's model."""

    def __init__(self) -> None:
        import anthropic

        s = get_settings()
        self.settings = s
        self.client = anthropic.Anthropic(
            api_key=s.anthropic_api_key or None,
            timeout=anthropic.Timeout(600.0, connect=5.0),
            max_retries=2,
        )

    def ask(self, *, model: str, system: str, prompt: str, schema: dict):
        from app.rag.llm import _usage_tokens
        from app.services.weekly_review import ModelReply, ReviewFailed

        s = self.settings
        kwargs: dict = {
            "model": model,
            "max_tokens": s.helper_max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {
                "effort": s.anthropic_effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        }
        info = MODELS.get(model)
        if not s.anthropic_thinking and info and info.thinking_off:
            kwargs["thinking"] = {"type": info.thinking_off}
        msg = self.client.messages.create(**kwargs)
        tokens = _usage_tokens(getattr(msg, "usage", None))
        if msg.stop_reason in ("refusal", "max_tokens"):
            raise ReviewFailed(f"the assistant stopped early ({msg.stop_reason})", **tokens)
        text = next((b.text for b in msg.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ReviewFailed("the assistant's answer wasn't valid", **tokens) from exc
        return ModelReply(data, model=msg.model, **tokens)


def get_model():
    """The model, or None when the assistant is off (LLM_PROVIDER=offline)."""
    if get_settings().llm_provider != "anthropic":
        return None
    return AnthropicHelper()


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
    recipe = recipes.get(head_start.recipe)
    if recipe is None:
        return _finish(db, head_start, "failed", "This duty's recipe isn't one Hunter has.")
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
        proposed = recipe.prepare(db, head_start, model)
    except RecipeFailed as exc:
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
    if recipe.sends_itself:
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
