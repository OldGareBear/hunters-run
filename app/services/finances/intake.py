"""Taking management's monthly reports in: from the inbox, a message from an active
board member or management (forwarded or sent), whose sender checks out, with a PDF that
reads as a monthly financial report, is kept as a FinanceReport, once per file.

Each message is looked at once (FinanceScan), so a big one isn't fetched every pass. The
inbox is opened read-only, as for the rest of the portal's reading."""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import FinanceReport, FinanceScan, User
from app.permissions import Role
from app.services.finances import pdfs

log = logging.getLogger(__name__)

SENDER_ROLES = (Role.ADMIN.value, Role.BOARD.value, Role.MANAGEMENT.value)
MAX_FILES = 12  # reports kept from one message (a forward of a year's reports)
SCAN_SECONDS = 120


def _senders(db: Session) -> dict[str, User]:
    users = db.scalars(select(User).where(User.is_active.is_(True), User.role.in_(SENDER_ROLES)))
    return {u.email.lower(): u for u in users}


def report_files(raw: bytes) -> list[tuple[str, bytes]]:
    """Every PDF in the message, forwarded messages inside it included, that reads as a
    monthly financial report."""
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    out, seen = [], set()
    for part in msg.walk():
        name = part.get_filename() or ""
        if part.get_content_type() != "application/pdf" and not name.lower().endswith(".pdf"):
            continue
        data = part.get_payload(decode=True) or b""
        if not data.startswith(b"%PDF") or hashlib.sha256(data).hexdigest() in seen:
            continue
        seen.add(hashlib.sha256(data).hexdigest())
        try:
            texts = pdfs.page_texts(data)
        except pdfs.NotAPdf:
            continue
        if pdfs.looks_like_report(texts):
            out.append((" ".join(name.split())[:255] or "report.pdf", data))
        if len(out) >= MAX_FILES:
            break
    return out


def sender_of(
    raw: bytes, senders: dict[str, User], vouched: frozenset[str] = frozenset()
) -> tuple[str, str, str]:
    """(from address, Message-ID, subject) when the message is from an active board
    member, admin or management and its sender checks out by its own headers, or when the
    inbox read already kept it (vouched: its sender checked out and a board member is on
    it, or a board member accepted it), such as a manager's reply to the treasurer who
    isn't on the People page; ("", ...) otherwise."""
    from app.services.inbound_email import checks_out

    msg = BytesParser(policy=policy.default).parsebytes(raw)
    message_id = (msg.get("Message-ID") or "").strip()[:500]
    froms = getaddresses([str(f) for f in msg.get_all("From") or []])
    subject = " ".join(str(msg.get("Subject", "")).split())[:500]
    if len(froms) != 1:
        return "", message_id, subject
    address = froms[0][1].strip().lower()
    if message_id not in vouched and (address not in senders or not checks_out(msg, address)):
        return "", message_id, subject
    return address, message_id, subject


def keep(
    db: Session,
    *,
    filename: str,
    data: bytes,
    message_id: str = "",
    from_email: str = "",
    subject: str = "",
) -> FinanceReport | None:
    """Keep one report, unless the same file is kept already."""
    digest = hashlib.sha256(data).hexdigest()
    if db.scalar(select(FinanceReport.id).where(FinanceReport.sha256 == digest)):
        return None
    report = FinanceReport(
        message_id=message_id,
        from_email=from_email,
        subject=subject,
        filename=filename,
        size=len(data),
        sha256=digest,
        data=data,
        statement={},
    )
    db.add(report)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return None
    return report


def _scanned(db: Session, key: str, outcome: str) -> None:
    db.add(FinanceScan(message_key=key[:600], outcome=outcome[:80]))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()


def scan(db: Session, *, mailbox=None) -> int:
    """Look at the inbox's messages from the last FINANCE_REVIEW_LOOKBACK_DAYS not looked
    at before, and keep the reports in them. Returns how many reports were kept."""
    from app.services.inbound_email import GmailMailbox, InboxError, kept_ids

    s = get_settings()
    if not s.inbox_enabled:
        return 0
    kept = 0
    box = None
    try:
        box = mailbox or GmailMailbox()
        since = (utcnow() - timedelta(days=s.finance_review_lookback_days)).date()
        done = set(db.scalars(select(FinanceScan.message_key)))
        senders = _senders(db)
        max_bytes = s.finance_review_max_mb * 1024 * 1024
        stop_at = time.monotonic() + SCAN_SECONDS
        for uid, message_id, size in box.recent(since):
            key = message_id or f"uid:{uid}"
            if key in done:
                continue
            if time.monotonic() > stop_at:
                break
            if size > max_bytes:
                _scanned(db, key, "too big")
                continue
            if size < 20_000:  # too small to carry a report
                _scanned(db, key, "no report")
                continue
            raw = box.fetch(uid)
            vouched = frozenset(kept_ids(db, {message_id})) if message_id else frozenset()
            sender, msg_id, subject = sender_of(raw, senders, vouched)
            if not sender:
                _scanned(db, key, "not from the board or management")
                continue
            files = report_files(raw)
            for name, data in files:
                if keep(
                    db,
                    filename=name,
                    data=data,
                    message_id=msg_id,
                    from_email=sender,
                    subject=subject,
                ):
                    kept += 1
            _scanned(db, key, f"{len(files)} reports")
    except InboxError as exc:
        db.rollback()
        log.warning("finance review: couldn't read the inbox: %s", exc)
    finally:
        if box is not None:
            box.close()
    if kept:
        log.info("finance review: kept %d reports", kept)
    return kept
