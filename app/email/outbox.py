"""Transactional outbox: enqueue emails in the same DB transaction as the change
that caused them, then deliver with retries (inline after commit, or via the worker).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.email.providers import EmailSendError, OutgoingEmail, get_provider
from app.email.subjects import with_prefix
from app.models import EmailAttachment, EmailMessage, User
from app.permissions import Role

log = logging.getLogger(__name__)

_env = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parent.parent / "templates" / "emails"),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def render(template: str, **ctx) -> tuple[str, str]:
    """Render `<template>.txt` and `<template>.html`; returns (text, html)."""
    s = get_settings()
    ctx = {"hoa_name": s.hoa_name, "base_url": s.base_url.rstrip("/"), **ctx}
    text = _env.get_template(f"{template}.txt").render(**ctx)
    html = _env.get_template(f"{template}.html").render(**ctx)
    return text, html


def _addresses(field: str) -> set[str]:
    return {a.strip().lower() for a in field.split(",") if a.strip()}


def management_addresses(db: Session) -> set[str]:
    """The management company: active management users and MANAGEMENT_NOTIFY_EMAILS."""
    users = db.scalars(
        select(User.email).where(User.is_active.is_(True), User.role == Role.MANAGEMENT.value)
    )
    return {e.lower() for e in users} | {e.lower() for e in get_settings().management_notify_list}


def subject_for(db: Session, subject: str, to: str, cc: str = "") -> str:
    """The subject as sent: with the community's prefix whenever management is on it."""
    if (_addresses(to) | _addresses(cc)) & management_addresses(db):
        return with_prefix(subject, get_settings().management_prefix)
    return subject


def enqueue(
    db: Session,
    *,
    to: str,
    subject: str,
    template: str,
    kind: str,
    blast_id: int | None = None,
    cc: str = "",
    reply_to: str = "",
    attachments: list[tuple[str, str, bytes]] | None = None,
    **ctx,
) -> EmailMessage:
    """Queue one message. `to` and `cc` may hold several addresses, comma separated.
    With management on To or Cc, the subject starts with the community's prefix.
    `attachments` are (filename, content type, bytes); they're kept only until the
    message has gone."""
    text, html = render(template, **ctx)
    msg = EmailMessage(
        to_email=to,
        cc_email=cc,
        reply_to=reply_to,
        subject=subject_for(db, subject, to, cc),
        text_body=text,
        html_body=html,
        kind=kind,
        blast_id=blast_id,
    )
    db.add(msg)
    if attachments:
        db.flush()
        for filename, content_type, data in attachments:
            db.add(
                EmailAttachment(
                    message_id=msg.id, filename=filename, content_type=content_type, data=data
                )
            )
    return msg


# Bodies the portal doesn't keep once the message has gone (or will never go).
# Invites and resets carry a working sign-in link whose token is stored only as a hash.
# Messages to management hold a homeowner's question; the inboxes are the record.
# Weekly reviews quote board-only or management-only documents; the review page keeps
# what was sent, for admins.
# A submitted form is kept as the submission itself, and a head start's email to the
# board on its item (it may quote board-only documents). The note before a board meeting
# sums up homeowners' email, which the portal keeps (as documents, for the board).
UNKEPT_KINDS = (
    "invite",
    "reset",
    "escalation",
    "weekly",
    "form",
    "setup_help",
    "head_start",
    "meeting_brief",
)


# Mail to everyone that a person can turn off on their account page (announcements, and a
# new poll's notice): sent as bulk mail, with an unsubscribe header.
BROADCAST_KINDS = ("blast", "poll")


def _forget_body(m: EmailMessage) -> None:
    if m.kind in UNKEPT_KINDS and m.status in ("sent", "failed"):
        m.text_body = m.html_body = ""


def _attachments(db: Session, m: EmailMessage) -> list[tuple[str, str, bytes]]:
    rows = db.scalars(
        select(EmailAttachment)
        .where(EmailAttachment.message_id == m.id)
        .order_by(EmailAttachment.id)
    )
    return [(a.filename, a.content_type, a.data) for a in rows]


def _backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(2 ** (attempts - 1), 60))


LEASE = timedelta(minutes=10)


def _claim(db: Session, limit: int) -> list[EmailMessage]:
    """Claim due messages with a lease, so a crashed worker's batch is retried later
    and concurrent workers never send the same message (SKIP LOCKED on Postgres)."""
    now = utcnow()
    q = (
        select(EmailMessage)
        .where(
            EmailMessage.status.in_(("pending", "sending")),
            EmailMessage.next_attempt_at <= now,
        )
        .order_by(EmailMessage.id)
        .limit(limit)
    )
    if db.get_bind().dialect.name == "postgresql":
        q = q.with_for_update(skip_locked=True)
    batch = list(db.scalars(q))
    for m in batch:
        m.status = "sending"
        m.next_attempt_at = now + LEASE
    db.commit()
    return batch


def deliver_pending(db: Session, *, limit: int = 200) -> int:
    """Send due messages; returns how many were sent."""
    s = get_settings()
    provider = get_provider()
    sent = 0
    for m in _claim(db, limit):
        m.attempts += 1
        headers = {}
        if m.kind in BROADCAST_KINDS:
            headers["List-Unsubscribe"] = f"<{s.base_url.rstrip('/')}/account>"
        try:
            m.provider_message_id = provider.send(
                OutgoingEmail(
                    to=m.to_email,
                    cc=m.cc_email,
                    reply_to=m.reply_to,
                    subject=m.subject,
                    text=m.text_body,
                    html=m.html_body,
                    kind="broadcast" if m.kind in BROADCAST_KINDS else "transactional",
                    headers=headers,
                    attachments=_attachments(db, m),
                )
            )
            m.status = "sent"
            m.sent_at = utcnow()
            m.last_error = ""
            sent += 1
        except EmailSendError as exc:
            m.last_error = str(exc)[:1000]
            if exc.permanent or m.attempts >= s.email_max_attempts:
                m.status = "failed"
            else:
                m.status = "pending"
                m.next_attempt_at = utcnow() + _backoff(m.attempts)
            log.warning("email %s failed: %s", m.id, exc)
        except Exception as exc:  # unexpected provider bug: retry later, don't crash the loop
            m.last_error = f"unexpected: {exc}"[:1000]
            m.status = "pending" if m.attempts < s.email_max_attempts else "failed"
            m.next_attempt_at = utcnow() + _backoff(m.attempts)
            log.exception("email %s failed unexpectedly", m.id)
        _forget_body(m)
        if m.status in ("sent", "failed"):
            db.execute(delete(EmailAttachment).where(EmailAttachment.message_id == m.id))
        db.commit()
    return sent
