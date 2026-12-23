"""Background worker: for every community, reads the inbox people cc (and indexes its
threads for Hunter), runs the board's automations on the mail they watch, reviews
management's monthly financial reports for the treasurer, reads the
board's own calendar, runs the weekly review, sends the note before each board meeting,
delivers the email outbox, syncs the document stores, sorts new documents into the
taxonomy and prunes expired rows.

Run: python -m app.worker            (loops forever)
     python -m app.worker --once     (one pass, e.g. from cron)
"""

from __future__ import annotations

import argparse
import logging
import signal
import time
from datetime import timedelta

from sqlalchemy import delete, select

from app.config import get_settings
from app.db import get_engine, session_factory, utcnow
from app.email.outbox import deliver_pending
from app.models import Community, EmailMessage, LoginAttempt, PasswordReset, UserSession
from app.tenancy import for_community, require_community

log = logging.getLogger("app.worker")
_stop = False


def _handle_stop(*_):
    global _stop
    _stop = True


def prune(db) -> None:
    now = utcnow()
    db.execute(delete(UserSession).where(UserSession.expires_at < now))
    db.execute(delete(PasswordReset).where(PasswordReset.expires_at < now - timedelta(days=1)))
    db.execute(delete(LoginAttempt).where(LoginAttempt.created_at < now - timedelta(days=30)))
    # Delivered email after 30 days. Announcements' messages stay: their page counts them.
    db.execute(
        delete(EmailMessage).where(
            EmailMessage.status == "sent",
            EmailMessage.blast_id.is_(None),
            EmailMessage.sent_at < now - timedelta(days=30),
        )
    )
    from app.services import inbound_email

    inbound_email.prune(db)
    from app.services import automations

    automations.prune(db)
    db.commit()


# When this process last did each community's timed work, by community (and store).
_last_sync: dict[tuple[int, str], float] = {}
_last_review: dict[int, float] = {}
REVIEW_CHECK_EVERY_SECONDS = 15 * 60


def maybe_run_weekly_review(db, now: float, *, force: bool = False) -> None:
    """Run the weekly review once it's due (checked every 15 minutes, or now when forced)."""
    cid = require_community()
    last = _last_review.get(cid)
    if not force and last and now - last < REVIEW_CHECK_EVERY_SECONDS:
        return
    _last_review[cid] = now
    from app.services import weekly_review

    try:
        queued = weekly_review.run_if_due(db)
    except Exception:  # a bad review mustn't stop email delivery
        db.rollback()
        log.exception("weekly review failed")
        return
    if queued:
        log.info("weekly review: queued %d emails", queued)


def maybe_sync_board_calendar(db) -> None:
    """Read the board's own calendar once every BOARD_CALENDAR_SYNC_DAYS (kept in the
    database, so it holds across restarts and several workers)."""
    from app.services import board_meetings

    try:
        result = board_meetings.sync_if_due(db)
    except Exception:  # an unreadable calendar mustn't stop email delivery
        db.rollback()
        log.exception("reading the board's calendar failed")
        return
    if result:
        log.info("board calendar: %s", result)


def maybe_send_meeting_briefs(db) -> None:
    """Send the note before any board meeting it's due for (in the hour or two before)."""
    from app.services import meeting_briefs

    try:
        queued = meeting_briefs.run_if_due(db)
    except Exception:
        db.rollback()
        log.exception("the note before a board meeting failed")
        return
    if queued:
        log.info("meeting brief: queued %d emails", queued)


def maybe_read_inbox(db) -> None:
    """Read the inbox people cc every INBOX_FETCH_HOURS (the last read is kept in the
    database, so this holds across restarts and several workers)."""
    from app.services import inbound_email

    try:
        if inbound_email.due(db):
            inbound_email.fetch(db)
    except Exception:  # a bad read mustn't stop email delivery
        db.rollback()
        log.exception("reading the inbox failed")


def maybe_run_automations(db) -> None:
    """Check the mail automations caught, and forward or ask for approval
    (app/services/automations.py), then run the scheduled ones that are due
    (app/services/scheduled_automations.py). Runs each pass, right after the inbox read."""
    from app.services import automations, scheduled_automations

    for name, step in (
        ("mail", automations.run_pending),
        ("scheduled", scheduled_automations.run_due),
    ):
        try:
            result = step(db)
        except Exception:  # a bad automation mustn't stop email delivery
            db.rollback()
            log.exception("%s automations failed", name)
            continue
        if result.checked or result.left:
            log.info("%s automations: %s", name, result)


def maybe_index_email(db) -> None:
    """Index for Hunter the board email threads that have new messages."""
    from app.services import email_index

    try:
        email_index.index_waiting(db)
    except Exception:
        db.rollback()
        log.exception("indexing board email failed")


def maybe_sync(db, now: float, *, force: bool = False) -> None:
    """Sync each document store every DROPBOX_SYNC_MINUTES (several workers are safe)."""
    from app.services import store_sync
    from app.stores import stores

    cid, every = require_community(), get_settings().dropbox_sync_minutes * 60
    for store in stores(db):
        last = _last_sync.get((cid, store.key), 0.0)
        if not force and last and now - last < every:
            continue
        _last_sync[(cid, store.key)] = now
        try:
            result = store_sync.sync(db, store=store)
        except store_sync.SyncBusy:
            continue
        if result.error:
            log.error("community %s, %s sync: %s", cid, store.name, result.error)
        else:
            log.info("community %s, %s sync: %s", cid, store.name, result.summary())


def maybe_sort_documents(db) -> None:
    """Sort waiting documents into the taxonomy (new ones, changed ones, and all of them
    after a deploy that changes it). Bounded per pass; the rest wait for the next."""
    from app.services import doc_tagging

    try:
        run = doc_tagging.sort_waiting(db)
    except Exception:  # a bad sort mustn't stop the pruning
        db.rollback()
        log.exception("sorting documents failed")
        return
    if run.sorted:
        log.info("community %s, documents: %s", require_community(), run.summary())


def maybe_read_minutes(db) -> None:
    """Read new meeting minutes for action items, a few a pass (each is a model call).
    Not while the board has inferred todos paused or off."""
    from app.services import action_items

    if not get_settings().inferred_todos_enabled:
        return

    try:
        found = action_items.read_minutes(db)
    except Exception:
        db.rollback()
        log.exception("reading minutes for action items failed")
        return
    if found.read:
        log.info("community %s, minutes read: %d, action items: %d", require_community(),
                 found.read, len(found.added))  # fmt: skip


def maybe_check_suggestions(db) -> None:
    """Check open suggestions again against newer documents and email, a few a pass."""
    from app.services import suggestion_checks

    try:
        found = suggestion_checks.check(db)
    except Exception:
        db.rollback()
        log.exception("checking suggestions failed")
        return
    if found.checked:
        log.info("community %s, suggestions checked: %d, withdrawn: %d, changed: %d",
                 require_community(), found.checked, len(found.withdrawn),
                 len(found.changed))  # fmt: skip


def maybe_read_reports(db) -> None:
    """Management's monthly reports (app/services/finances/reports.py): when an automation
    that's on waits for one or reads one, keep the reports that reached the inbox and read
    them, so the automation finds them when it runs."""
    from app.services import scheduled_automations
    from app.services.finances import reports

    if not scheduled_automations.needs_reports(db):
        return
    try:
        result = reports.run(db)
    except Exception:  # a bad report mustn't stop email delivery
        db.rollback()
        log.exception("reading reports failed")
        return
    log.info("community %s, reports: %s", require_community(), result)


def maybe_finish_head_starts(db) -> None:
    """Run head starts whose hand-off to the background was lost (Hunter's head start on
    a duty, app/services/helpers), and fail any stuck partway."""
    from app.services.helpers import runs

    try:
        ran = runs.pick_up(db)
    except Exception:
        db.rollback()
        log.exception("head starts failed")
        return
    if ran:
        log.info("community %s, head starts run: %d", require_community(), ran)


def maybe_start_head_starts(db) -> None:
    """Start the duty automations whose trigger is a due date (the monthly newsletter, on
    its due date) once per occurrence, and run them now. Ones started by a step being
    marked done are run by maybe_finish_head_starts."""
    from app.services import duty_automations
    from app.services.helpers import runs

    try:
        started = duty_automations.start_due(db)
        for head_start_id in started:
            runs.run(db, head_start_id)
    except Exception:
        db.rollback()
        log.exception("starting head starts failed")
        return
    if started:
        log.info("community %s, head starts started: %d", require_community(), len(started))


def maybe_embed(db) -> None:
    """Embed passages that have no vector from the embedder in use yet (after switching
    to Voyage, or a document indexed while Voyage was down), EMBED_PER_PASS at a time."""
    from app.rag import embed_pass

    limit = get_settings().embed_per_pass
    if not limit:
        return
    try:
        run = embed_pass.embed_waiting(db, limit=limit, seconds=300)
    except Exception:
        db.rollback()
        log.exception("embedding passages failed")
        return
    if run.done or run.error:
        log.info("community %s, search: %s", require_community(), run.summary())


def maybe_fingerprint(db) -> None:
    """Read documents indexed before editions were told apart by their text."""
    from app.services import editions

    try:
        done = editions.fill_missing(db)
        db.commit()
    except Exception:
        db.rollback()
        log.exception("fingerprinting documents failed")
        return
    if done:
        log.info("community %s, documents fingerprinted: %d", require_community(), done)


def maybe_trial_emails(db) -> None:
    """A new HOA's free month: remind its administrators near the end, then tell us."""
    from app.services import trial

    try:
        done = trial.remind_due(db)
    except Exception:
        db.rollback()
        log.exception("free month emails failed")
        return
    if done:
        log.info("community %s, free month: %s", require_community(), done)


def community_ids() -> list[int]:
    with get_engine().connect() as conn:  # communities has no row-level security
        return list(conn.scalars(select(Community.id).order_by(Community.id)))


def catch_up(db, automation_id: int | None = None) -> str:
    """What the hourly pass does with mail, now: read the inbox whether or not it's due,
    keep and read the reports that came with it, run the automations that are due, and
    send what they wrote. With automation_id, that scheduled automation then runs once
    more, outside its schedule (scheduled_automations.run_now). For a board member's
    "Check mail now" and "Run now", so nobody waits for the hour."""
    from app.services import automations, inbound_email, scheduled_automations
    from app.services.finances import reports

    done = []
    fetched = inbound_email.fetch(db)
    if fetched is not None:
        done.append(f"inbox: {fetched}")
    if scheduled_automations.needs_reports(db):
        done.append(f"reports: {reports.run(db, background=False)}")
    before = scheduled_automations.last_run_id(db, automation_id) if automation_id else None
    for name, step in (
        ("mail", automations.run_pending),
        ("scheduled", scheduled_automations.run_due),
    ):
        result = step(db)
        if result.checked or result.left:
            done.append(f"{name}: {result}")
    if automation_id is not None:
        if scheduled_automations.last_run_id(db, automation_id) != before:
            done.append("run now: it was due and ran on its own")  # once is enough
        else:
            done.append(f"run now: {scheduled_automations.run_now(db, automation_id)}")
    done.append(f"sent {deliver_pending(db)}")
    return "; ".join(done)


def run_once(*, force_sync: bool = False) -> int:
    """One pass over every community. force_sync syncs the stores now, e.g. from a schedule
    that runs hourly. One community's failure doesn't stop the others'."""
    sent = 0
    for cid in community_ids():
        with for_community(cid):
            try:
                sent += _run_once(force_sync=force_sync)
            except Exception:
                log.exception("worker pass failed for community %s", cid)
    return sent


def _run_once(*, force_sync: bool) -> int:
    db = session_factory()()
    try:
        maybe_read_inbox(db)
        maybe_run_automations(db)
        maybe_index_email(db)
        maybe_sync_board_calendar(db)
        maybe_run_weekly_review(db, time.monotonic(), force=force_sync)
        maybe_send_meeting_briefs(db)
        maybe_trial_emails(db)
        maybe_start_head_starts(db)
        maybe_read_reports(db)
        sent = deliver_pending(db)
        try:
            maybe_sync(db, time.monotonic(), force=force_sync)
        except Exception:  # a store that can't be built mustn't stop the pruning
            db.rollback()
            log.exception("document sync failed")
        maybe_sort_documents(db)
        maybe_read_minutes(db)
        maybe_finish_head_starts(db)
        maybe_embed(db)
        maybe_check_suggestions(db)
        maybe_fingerprint(db)
        prune(db)
        return sent
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.once:
        log.info("sent %d emails", run_once())
        return
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    log.info("worker started")
    while not _stop:
        try:
            sent = run_once()
            if sent:
                log.info("sent %d emails", sent)
        except Exception:
            log.exception("worker pass failed")
        time.sleep(args.interval)
    log.info("worker stopped")


if __name__ == "__main__":
    main()
