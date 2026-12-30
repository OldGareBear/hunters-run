"""Use cases for automations: write one in plain words, read back the card it became and
confirm it, pause, turn off or rewrite it, try it (on recent mail, or as if it ran now),
and approve or decline what waits for the board. What runs, and what the code keeps for
itself, is in app/services/automations.py (mail) and app/services/scheduled_automations.py
(on a schedule).

The board and management may write automations (Perm.AUTOMATIONS_MANAGE), but management
only ones that reach management alone: one that emails the board, or suggests todos for
it, needs the board (Perm.AUTOMATIONS_APPROVE) to write, change, turn on or off. Only the
board approves what waits for approval, and only the board may take the approval step away
or ask fewer times than the default (app/services/automation_approval.py): it's the board's
check on what goes out.

An automation tied to a duty (trigger "duty": app/services/duty_automations.py) is
set up on its duty's page, where its skill, note and start are chosen. Here it's listed
with the rest, for board members only, and the board may pause or turn it off; its
words and its runs live on its duty's page.

The portal's own automations (the weekly todo email, inferred todos, the note before
board meetings: app/services/starter_automations.py) are listed with the rest. They reach
the board, so only the board pauses, turns off or rewrites them; their words change the
community's settings for them, and the card says, from those settings, what they do.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import background as bg
from app.audit import audit
from app.config import get_settings
from app.models import Automation, AutomationRun, as_utc
from app.permissions import Perm, has_perm
from app.services import automation_approval as approval
from app.services import automation_reads as reads
from app.services import automations as svc
from app.services import duty_automations as duty_autos
from app.services import management
from app.services import scheduled_automations as scheduled
from app.services import starter_automations as starters
from app.services.reservations import tz
from app.usecases.base import Actor, Done, NotFound, Person, UseCaseError

MAX_WROTE = svc.MAX_WROTE

STATUS_WORDS = {
    svc.DRAFT: "Not on yet: check the card and turn it on",
    svc.ON: "On",
    svc.PAUSED: "Paused",
    svc.OFF: "Off",
}
RUN_WORDS = {
    svc.WAITING_CHECK: "Waiting to be checked",
    svc.CHECKING: "Being checked",
    svc.SKIPPED: "Not forwarded",
    svc.WAITING_APPROVAL: "Waiting for a board member's approval",
    svc.SENDING: "Sending",
    svc.SENT: "Forwarded to management",
    svc.DECLINED: "Declined",
    svc.FAILED: "Couldn't be sent",
}


@dataclass(frozen=True)
class RunView:
    id: int
    automation_id: int
    automation_name: str
    subject: str
    from_email: str
    when: str  # "December 11 at 2:05 PM", in the community's time
    status: str
    status_words: str
    reason: str
    quote: str
    facts: tuple[str, ...]
    note: str
    decided_by: Person | None
    may_decide: bool  # waiting, and the person may approve
    scheduled: bool = False  # a scheduled run: facts are its email's lines, todos it added
    todos: tuple[str, ...] = ()


@dataclass(frozen=True)
class AutomationView:
    id: int
    name: str
    wrote: str
    senders: tuple[str, ...]
    test: str
    note_ask: str
    status: str
    status_words: str
    approvals_left: int
    builtin: str
    created_by: Person | None
    runs: tuple[RunView, ...] = ()
    does: str = ""  # a starter: what it does, written from the settings in force
    never: str = ""
    may_change: bool = True
    # A scheduled one: its card in plain words.
    trigger: str = "email"
    when: str = ""
    next_time: str = ""
    reads: str = ""
    reads_as: str = ""
    does_words: str = ""
    ask: str = ""
    emails_management: bool = False
    # The approval step, in plain words, and whether it can be changed in the words.
    approval: str = ""
    approval_mode: str = ""
    # Whether it would email management at all: every forward does, and a scheduled one
    # that tells management. With nobody in the Management role, it sends nothing.
    reaches_management: bool = False
    # One tied to a duty: the duty, set up and run on its page.
    duty_id: int | None = None
    duty_title: str = ""


@dataclass(frozen=True)
class PreviewView:
    nothing: bool
    subject: str
    lines: tuple[str, ...]
    todos: tuple[str, ...]


@dataclass(frozen=True)
class TrialView:
    subject: str
    from_email: str
    when: str
    fits: bool
    why: str
    note: str


STARTER_WORDS = {
    svc.ON: "It's on.",
    svc.PAUSED: "Paused. It won't run until someone turns it back on.",
    svc.OFF: "Turned off. Turn it back on here whenever you like.",
}


def _enabled() -> None:
    if not svc.enabled():
        raise NotFound("Automations are turned off.")


def _when(at: datetime) -> str:
    local = as_utc(at).astimezone(tz())
    return f"{local:%B} {local.day} at {local:%-I:%M %p}"


def _status_words(run: AutomationRun) -> str:
    """What became of a run. A forward goes to management; a scheduled run's email goes to
    whoever its automation names."""
    auto = run.automation
    if run.status == svc.SENT and auto.trigger == "schedule" and auto.recipients:
        names = [scheduled.recipient_name(g) for g in auto.recipients]
        return "Emailed to " + " and ".join(names)
    return RUN_WORDS.get(run.status, run.status)


def _run_view(run: AutomationRun, actor: Actor) -> RunView:
    return RunView(
        id=run.id,
        automation_id=run.automation_id,
        automation_name=run.automation.name,
        subject=run.subject,
        from_email=run.from_email,
        when=_when(run.created_at),
        status=run.status,
        status_words=_status_words(run),
        reason=run.reason,
        quote=run.quote,
        facts=tuple(run.facts or []),
        note=run.note,
        decided_by=Person.of(run.decided_by),
        may_decide=run.status == svc.WAITING_APPROVAL
        and has_perm(actor.user, Perm.AUTOMATIONS_APPROVE),
        scheduled=run.automation.trigger == "schedule",
        todos=tuple(t for t in (run.note or "").split("\n") if t)
        if run.automation.trigger == "schedule"
        else (),
    )


def _is_duty(row: Automation) -> bool:
    return row.trigger == duty_autos.DUTY


def _may_see(row: Automation, actor: Actor) -> bool:
    """A duty's automation prepares the board's own work, so only those who see Hunter's
    head starts (the board) see it."""
    return not _is_duty(row) or has_perm(actor.user, Perm.HEAD_STARTS)


def _reaches_board(row: Automation) -> bool:
    return _is_duty(row) or scheduled.reaches_board(row)


def _duty_card(db: Session, row: Automation) -> dict:
    if not _is_duty(row) or db is None:
        return {}
    from app.services import duty_triggers

    return {
        "when": duty_triggers.describe(row.schedule or {}, duty_autos.step_title(db, row)),
        "does": duty_autos.describe(db, row),
        "ask": row.ask or "",
    }


def _view(
    row: Automation,
    actor: Actor,
    runs: list[AutomationRun] | None = None,
    db: Session | None = None,
) -> AutomationView:
    st = starters.starter(row)
    board_only = bool(st) or _reaches_board(row)
    may = has_perm(actor.user, Perm.AUTOMATIONS_APPROVE if board_only else Perm.AUTOMATIONS_MANAGE)
    card = scheduled.describe(row) if row.trigger == "schedule" else _duty_card(db, row)
    emails_management = "management" in (row.recipients or []) and scheduled.EMAIL in (
        row.does or []
    )
    step = ""
    if not st and not _is_duty(row) and (row.trigger != "schedule" or emails_management):
        step = approval.describe(
            row, "email to management" if row.trigger == "schedule" else "forward"
        )
    return AutomationView(
        id=row.id,
        name=row.name,
        wrote=row.wrote,
        senders=tuple(row.senders or []),
        test=row.test,
        note_ask=row.note_ask,
        status=row.status,
        status_words=STATUS_WORDS.get(row.status, row.status),
        approvals_left=row.approvals_left,
        builtin=row.builtin,
        created_by=Person.of(row.created_by),
        runs=tuple(_run_view(r, actor) for r in runs or []),
        does=st.describe(get_settings()) if st else "",
        never=st.never if st else "",
        may_change=may,
        trigger=row.trigger or "email",
        when=card.get("when", ""),
        next_time=card.get("next", ""),
        reads=card.get("reads", ""),
        reads_as=card.get("as", ""),
        does_words=card.get("does", ""),
        ask=card.get("ask", ""),
        emails_management=emails_management,
        approval=step,
        approval_mode=approval.of(row).mode if step else "",
        reaches_management=not st and ((row.trigger or "email") == "email" or emails_management),
        duty_id=row.duty_id if _is_duty(row) else None,
        duty_title=row.duty.title if _is_duty(row) and row.duty is not None else "",
    )


def _get(db: Session, automation_id: int, actor: Actor | None = None) -> Automation:
    row = db.get(Automation, automation_id)
    if row is None or (actor is not None and not _may_see(row, actor)):
        raise NotFound("There's no such automation.")
    return row


def _not_duty(row: Automation) -> None:
    if _is_duty(row):
        raise UseCaseError("This one is set up on its duty's page. Change it there.")


def _get_run(db: Session, run_id: int) -> AutomationRun:
    run = db.get(AutomationRun, run_id)
    if run is None:
        raise NotFound("There's no such forward.")
    return run


def everything(db: Session, actor: Actor) -> tuple[AutomationView, ...]:
    """Every automation, the ones on first."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    starters.ensure(db)
    db.commit()
    order = {svc.ON: 0, svc.DRAFT: 1, svc.PAUSED: 2, svc.OFF: 3}
    rows = [
        r
        for r in db.scalars(select(Automation).order_by(Automation.created_at.desc())).all()
        if _may_see(r, actor)
    ]
    return tuple(_view(r, actor, db=db) for r in sorted(rows, key=lambda r: order.get(r.status, 9)))


def management_reach(db: Session, actor: Actor) -> management.Reach:
    """Who an automation that reaches management would email right now: the people with
    the Management role. Nobody means it sends nothing to management, and the page says so."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    return management.reach(db)


def waiting(db: Session, actor: Actor) -> tuple[RunView, ...]:
    """Forwards waiting for a board member's approval."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    runs = db.scalars(
        select(AutomationRun)
        .where(AutomationRun.status == svc.WAITING_APPROVAL)
        .order_by(AutomationRun.created_at)
    ).all()
    return tuple(_run_view(r, actor) for r in runs)


def one(db: Session, actor: Actor, automation_id: int, runs: int = 50) -> AutomationView:
    """One automation's card, and what it did with the mail it looked at, newest first."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id, actor)
    if row.builtin:
        starters.ensure(db)
        db.commit()
    if _is_duty(row):
        return _view(row, actor, db=db)
    recent = db.scalars(
        select(AutomationRun)
        .where(AutomationRun.automation_id == row.id)
        .order_by(AutomationRun.created_at.desc(), AutomationRun.id.desc())
        .limit(runs)
    ).all()
    return _view(row, actor, list(recent))


def _compile(db: Session, wrote: str, before: Automation | None = None) -> svc.Card:
    try:
        return svc.compile_card(db, wrote, before)
    except svc.CompileError as exc:
        raise UseCaseError(str(exc)) from exc


def _may_set_approval(actor: Actor, card: svc.Card) -> None:
    if approval.lowers_board_check(card.approval or approval.default()) and not has_perm(
        actor.user, Perm.AUTOMATIONS_APPROVE
    ):
        raise UseCaseError(
            "Only a board member can let it send without a board member's yes, or ask "
            "fewer times than the first "
            f"{approval.default().count}. Leave that out, and the board approves its first ones."
        )


def write(db: Session, actor: Actor, *, wrote: str) -> Done:
    """Turn what someone wrote into a card to check. Nothing runs until it's turned on."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    card = _compile(db, wrote)
    if scheduled.card_reaches_board(card):
        actor.require(Perm.AUTOMATIONS_APPROVE)
    _may_set_approval(actor, card)
    row = svc.save_draft(db, actor.user, wrote, card)
    audit(db, "automation.written", actor=actor.user, ip=actor.ip,
          target_type="automation", target_id=row.id, name=row.name)  # fmt: skip
    db.commit()
    return Done("Here's what it will do. Check it, then turn it on.", row.id)


def rewrite(db: Session, actor: Actor, automation_id: int, *, wrote: str) -> Done:
    """Change an automation by changing its words. One that was on waits for a new yes."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id, actor)
    _not_duty(row)
    if row.builtin:
        return _rewrite_starter(db, actor, row, wrote)
    if scheduled.reaches_board(row):
        actor.require(Perm.AUTOMATIONS_APPROVE)
    was_on = row.status == svc.ON
    card = _compile(db, wrote, row)
    if scheduled.card_reaches_board(card):
        actor.require(Perm.AUTOMATIONS_APPROVE)
    _may_set_approval(actor, card)
    changed = svc.update_from_words(db, row, wrote, card)
    audit(db, "automation.rewritten", actor=actor.user, ip=actor.ip,
          target_type="automation", target_id=row.id, name=row.name, changed=changed)  # fmt: skip
    db.commit()
    what = f" It changed {_and(changed)}." if changed else " The card is the same as before."
    if was_on:
        return Done(f"Saved.{what} Check the new card, then turn it back on.", row.id)
    return Done(f"Saved.{what} Check the card, then turn it on.", row.id)


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _rewrite_starter(db: Session, actor: Actor, row: Automation, wrote: str) -> Done:
    """A starter's new words, read into its settings. Only the board, since it reaches
    the board."""
    actor.require(Perm.AUTOMATIONS_APPROVE)
    try:
        changed = starters.rewrite(db, row, actor.user, wrote)
    except svc.CompileError as exc:
        raise UseCaseError(str(exc)) from exc
    audit(db, "automation.rewritten", actor=actor.user, ip=actor.ip, target_type="automation",
          target_id=row.id, name=row.name, changed=changed)  # fmt: skip
    db.commit()
    if not changed:
        return Done("Saved your words. What it does didn't change.", row.id)
    return Done(f"Saved. Changed {', '.join(changed)}. The card shows what it does now.", row.id)


def set_status(db: Session, actor: Actor, automation_id: int, *, status: str) -> Done:
    """Turn it on, pause it, or turn it off."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id, actor)
    if row.builtin or _reaches_board(row):
        actor.require(Perm.AUTOMATIONS_APPROVE)
    if _is_duty(row) and status == svc.ON and row.duty_id is None:
        raise UseCaseError("Its duty was deleted, so there's nothing for it to prepare.")
    try:
        if row.builtin:
            starters.set_status(db, row, status)
        else:
            svc.set_status(row, status)
    except (svc.RunError, svc.CompileError) as exc:
        raise UseCaseError(str(exc)) from exc
    audit(db, f"automation.{status}", actor=actor.user, ip=actor.ip,
          target_type="automation", target_id=row.id)  # fmt: skip
    db.commit()
    if row.builtin or _is_duty(row):
        return Done(STARTER_WORDS[status], row.id)
    if row.trigger == "schedule":
        when = scheduled.describe_schedule(row.schedule or {}).lower()
        words = {
            svc.ON: f"It's on. It runs {when}.",
            svc.PAUSED: "Paused. It won't run until someone turns it back on.",
            svc.OFF: "Turned off. It won't run again unless someone turns it back on.",
        }
        return Done(words[status], row.id)
    words = {
        svc.ON: "It's on. It looks at new mail each hour.",
        svc.PAUSED: "Paused. Mail it already caught waits until you turn it back on.",
        svc.OFF: "Turned off. It won't look at any more mail.",
    }
    return Done(words[status], row.id)


def try_it(db: Session, actor: Actor, automation_id: int) -> tuple[TrialView, ...]:
    """What it would do with the latest mail the portal kept from its senders. Sends nothing."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id, actor)
    _not_duty(row)
    if row.builtin or row.trigger == "schedule":
        raise UseCaseError("This one doesn't read mail, so there's nothing to try it on.")
    try:
        trials = svc.try_on_recent(db, row)
    except svc.CompileError as exc:
        raise UseCaseError(str(exc)) from exc
    return tuple(
        TrialView(t.subject, t.from_email, _when(t.received_at), t.fits, t.why, t.note)
        for t in trials
    )


def run(db: Session, actor: Actor, run_id: int) -> RunView:
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    return _run_view(_get_run(db, run_id), actor)


def decide(db: Session, actor: Actor, run_id: int, *, approve: bool) -> Done:
    """A board member's yes or no on a forward that waits for one."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_APPROVE)
    r = _get_run(db, run_id)
    try:
        if approve:
            svc.approve(db, r, actor.user)
        else:
            svc.decline(db, r, actor.user)
    except svc.RunError as exc:
        raise UseCaseError(str(exc)) from exc
    audit(db, "automation.forward_approved" if approve else "automation.forward_declined",
          actor=actor.user, ip=actor.ip, target_type="automation_run", target_id=r.id)  # fmt: skip
    db.commit()
    if not approve:
        return Done("Declined. It won't be sent.", r.id)
    if r.status == svc.SENT:
        return Done("Forwarded to management.", r.id)
    return Done(f"It couldn't be sent: {r.reason}", r.id)


def preview(db: Session, actor: Actor, automation_id: int) -> PreviewView:
    """What a scheduled one would send and suggest if it ran now. Sends and saves nothing."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id, actor)
    _not_duty(row)
    if row.trigger != "schedule":
        raise UseCaseError("This one runs when mail comes in. Try it on recent mail instead.")
    if scheduled.reaches_board(row):
        actor.require(Perm.AUTOMATIONS_APPROVE)
    try:
        c = scheduled.preview(db, row)
    except svc.RunError as exc:
        raise UseCaseError(str(exc)) from exc
    return PreviewView(c.nothing, c.subject, tuple(c.lines), tuple(t.title for t in c.todos))


# --- Running now ---------------------------------------------------------------------------


def _catch_up(automation_id: int | None = None) -> None:
    from app.db import session_factory
    from app.worker import catch_up

    db = session_factory()()
    try:
        catch_up(db, automation_id)
    finally:
        db.close()


def check_now(db: Session, actor: Actor, *, start=None) -> Done:
    """Do now what the hourly pass does with mail: read the inbox, read any reports that
    came, and run the automations that are due. Starts it and returns; it takes a minute
    or two, and what it does shows on each automation's page."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    start = start or bg.start
    if not start("catch-up", _catch_up):
        raise UseCaseError("It couldn't start just now. The hourly pass will do it.")
    audit(db, "automation.check_now", actor=actor.user, ip=actor.ip)
    db.commit()
    return Done("Checking mail now. Anything it starts shows here in a minute or two.")


def run_now(db: Session, actor: Actor, automation_id: int, *, start=None) -> Done:
    """Run a scheduled automation once now, as if it were due, after reading the inbox
    and any reports that came: it emails the people it reaches, and its schedule is
    untouched. Asking runs it at most once every few minutes."""
    _enabled()
    actor.require(Perm.AUTOMATIONS_MANAGE)
    row = _get(db, automation_id, actor)
    _not_duty(row)
    if row.trigger != "schedule":
        raise UseCaseError("This one runs when mail comes in. Check mail now instead.")
    if scheduled.reaches_board(row):
        actor.require(Perm.AUTOMATIONS_APPROVE)
    if row.status not in (svc.ON, svc.PAUSED):
        raise UseCaseError("Turn it on first. Try it now shows what it would send.")
    if scheduled.asked_lately(db, row.id):
        raise UseCaseError("It was asked to run a moment ago. Give it a few minutes.")
    start = start or bg.start
    if not start("catch-up", _catch_up, automation_id=row.id):
        raise UseCaseError("It couldn't start just now. Try again in a minute.")
    audit(db, "automation.run_now", actor=actor.user, ip=actor.ip,
          target_type="automation", target_id=row.id)  # fmt: skip
    db.commit()
    return Done(
        f"Running it now. It reads the inbox first, then emails {_reaches(row)}; "
        "the run shows here in a minute or two.",
        row.id,
    )


@dataclass(frozen=True)
class HeldMail:
    id: int
    from_email: str
    from_name: str
    subject: str
    held_at: datetime
    accepted: bool

    @property
    def when(self) -> str:
        from app.services.reservations import fmt_time, local

        at = local(self.held_at)
        return f"{at.strftime('%b %-d')}, {fmt_time(at)}"


def held_mail(db: Session, actor: Actor) -> tuple[HeldMail, ...]:
    """Mail from someone on the People page that the portal couldn't verify, so it wasn't
    read: the board sees it here and can accept what's real. Board only."""
    if not has_perm(actor.user, Perm.AUTOMATIONS_APPROVE):
        return ()
    from app.services import inbound_email

    names = {u.email.lower(): u.full_name for u in inbound_email._staff(db).values()}
    return tuple(
        HeldMail(
            r.id,
            r.from_email,
            names.get(r.from_email, ""),
            r.subject,
            as_utc(r.skipped_at),
            r.accepted_at is not None,
        )  # fmt: skip
        for r in inbound_email.held(db)
    )


def accept_mail(db: Session, actor: Actor, held_id: int, *, start=None) -> Done:
    """A board member says held mail is real: the portal reads it now as verified."""
    from app.models import InboxSkip
    from app.services import inbound_email

    actor.require(Perm.AUTOMATIONS_APPROVE)
    row = db.get(InboxSkip, held_id)
    if row is None or not row.from_email:
        raise UseCaseError("That email isn't waiting any more.")
    inbound_email.accept(db, row, actor.user)
    audit(db, "inbox.accept_held", actor=actor.user, ip=actor.ip,
          details={"from": row.from_email})  # fmt: skip
    db.commit()
    (start or bg.start)("catch-up", _catch_up)
    return Done(f"Accepted. The portal is reading the email from {row.from_email} now.", row.id)


def _reaches(row: Automation) -> str:
    names = [scheduled.recipient_name(g) for g in row.recipients or []]
    return " and ".join(names) or "the people it reaches"


# --- What reads the duty calendar ---------------------------------------------------------


@dataclass(frozen=True)
class DutyReader:
    """An automation that's on and works from the duty calendar, for the Duties page to
    name, so the page never describes an automation that's paused, off or reworded."""

    automation_id: int | None  # None for a starter nobody has opened yet
    name: str
    uses: str  # how it uses the calendar, in a few plain words
    builtin: str = ""  # a starter's key


_STARTER_USES = {
    "weekly_email": "emails people the duties due soon",
    "inferred_todos": "suggests action items from minutes, documents and email",
}


def reading_duties(db: Session, actor: Actor) -> tuple[DutyReader, ...]:
    """The automations that are on right now and read the duty calendar or add to its
    action items, starters first. Reading this changes nothing."""
    actor.require(Perm.DUTIES_MANAGE)
    s = get_settings()
    rows = db.scalars(select(Automation).order_by(Automation.created_at)).all()
    ids = {r.builtin: r.id for r in rows if r.builtin}
    found = [
        DutyReader(ids.get(st.key), st.name, _STARTER_USES[st.key], st.key)
        for st in starters.STARTERS
        if st.key in _STARTER_USES and starters.is_on(st, s)
    ]
    if not svc.enabled():
        return tuple(found)
    for r in rows:
        if r.builtin or r.trigger != "schedule" or r.status != svc.ON:
            continue
        reads_duties = bool({reads.CALENDAR_TODOS, reads.INFERRED_TODOS} & set(r.reads or []))
        suggests = scheduled.SUGGEST_TODOS in (r.does or [])
        if reads_duties or suggests:
            uses = "reads it" if not suggests else "suggests action items"
            if reads_duties and suggests:
                uses = "reads it and suggests action items"
            found.append(DutyReader(r.id, r.name, uses))
    return tuple(found)
