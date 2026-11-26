"""Pluggable email providers. All of them take one fully rendered message."""

from __future__ import annotations

import base64
import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage as MimeMessage
from email.utils import make_msgid
from threading import Lock
from typing import Protocol

import httpx

from app.config import Settings, get_settings

log = logging.getLogger(__name__)


@dataclass
class OutgoingEmail:
    to: str  # one or more addresses, comma separated
    subject: str
    text: str
    html: str = ""
    kind: str = "transactional"  # transactional | broadcast
    headers: dict[str, str] = field(default_factory=dict)
    cc: str = ""  # comma separated
    reply_to: str = ""  # overrides EMAIL_REPLY_TO for this message
    # (filename, content type, bytes)
    attachments: list[tuple[str, str, bytes]] = field(default_factory=list)


def _addresses(value: str) -> list[str]:
    return [a.strip() for a in value.split(",") if a.strip()]


class EmailSendError(Exception):
    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


class EmailProvider(Protocol):
    def send(self, msg: OutgoingEmail) -> str:
        """Send one message; return the provider's message id."""
        ...


class ConsoleProvider:
    """Development provider: logs messages and keeps them in memory (used by tests)."""

    def __init__(self) -> None:
        self.sent: list[OutgoingEmail] = []

    def send(self, msg: OutgoingEmail) -> str:
        self.sent.append(msg)
        log.info("EMAIL to=%s cc=%s subject=%r\n%s", msg.to, msg.cc, msg.subject, msg.text)
        return f"console-{len(self.sent)}"


def _mime(s: Settings, msg: OutgoingEmail) -> MimeMessage:
    m = MimeMessage()
    m["From"] = s.email_from
    m["To"] = ", ".join(_addresses(msg.to))
    if msg.cc:
        m["Cc"] = ", ".join(_addresses(msg.cc))
    m["Subject"] = msg.subject
    m["Message-ID"] = make_msgid()
    reply_to = msg.reply_to or s.email_reply_to
    if reply_to:
        m["Reply-To"] = reply_to
    for k, v in msg.headers.items():
        m[k] = v
    m.set_content(msg.text)
    if msg.html:
        m.add_alternative(msg.html, subtype="html")
    for filename, content_type, data in msg.attachments:
        maintype, _, subtype = (content_type or "application/octet-stream").partition("/")
        m.add_attachment(
            data, maintype=maintype, subtype=subtype or "octet-stream", filename=filename
        )
    return m


class SMTPProvider:
    def __init__(self, s: Settings) -> None:
        self.s = s

    def send(self, msg: OutgoingEmail) -> str:
        s = self.s
        mime = _mime(s, msg)
        try:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
                if s.smtp_starttls:
                    smtp.starttls(context=ssl.create_default_context())
                if s.smtp_username:
                    smtp.login(s.smtp_username, s.smtp_password)
                smtp.send_message(mime)
        except smtplib.SMTPRecipientsRefused as exc:
            raise EmailSendError(f"recipient refused: {exc}", permanent=True) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise EmailSendError(f"SMTP error: {exc}") from exc
        return str(mime["Message-ID"])


class SESProvider:
    def __init__(self, s: Settings) -> None:
        import boto3

        self.s = s
        self.client = boto3.client("sesv2", region_name=s.ses_region)

    def send(self, msg: OutgoingEmail) -> str:
        from botocore.exceptions import ClientError

        mime = _mime(self.s, msg)
        kwargs: dict = {
            "FromEmailAddress": self.s.email_from,
            "Destination": {"ToAddresses": _addresses(msg.to)},
            "Content": {"Raw": {"Data": mime.as_bytes()}},
        }
        if msg.cc:
            kwargs["Destination"]["CcAddresses"] = _addresses(msg.cc)
        if self.s.ses_configuration_set:
            kwargs["ConfigurationSetName"] = self.s.ses_configuration_set
        try:
            res = self.client.send_email(**kwargs)
        except ClientError as exc:
            code = exc.response["Error"].get("Code", "")
            # AccessDenied won't fix itself on a retry (e.g. a recipient that isn't
            # verified while the account is in the SES sandbox), so show it at once.
            permanent = code in {
                "MessageRejected",
                "MailFromDomainNotVerifiedException",
                "AccessDenied",
                "AccessDeniedException",
            }
            raise EmailSendError(f"SES error: {code}", permanent=permanent) from exc
        return res.get("MessageId", "")


class PostmarkProvider:
    API = "https://api.postmarkapp.com/email"

    def __init__(self, s: Settings) -> None:
        self.s = s
        self.http = httpx.Client(timeout=30)

    def send(self, msg: OutgoingEmail) -> str:
        s = self.s
        stream = (
            s.postmark_broadcast_stream if msg.kind == "broadcast" else s.postmark_message_stream
        )
        payload = {
            "From": s.email_from,
            "To": msg.to,
            "Subject": msg.subject,
            "TextBody": msg.text,
            "MessageStream": stream,
            "Headers": [{"Name": k, "Value": v} for k, v in msg.headers.items()],
        }
        if msg.html:
            payload["HtmlBody"] = msg.html
        if msg.cc:
            payload["Cc"] = ", ".join(_addresses(msg.cc))
        if msg.attachments:
            payload["Attachments"] = [
                {
                    "Name": name,
                    "ContentType": ctype,
                    "Content": base64.b64encode(data).decode(),
                }
                for name, ctype, data in msg.attachments
            ]
        if msg.reply_to or s.email_reply_to:
            payload["ReplyTo"] = msg.reply_to or s.email_reply_to
        try:
            res = self.http.post(
                self.API,
                json=payload,
                headers={
                    "Accept": "application/json",
                    "X-Postmark-Server-Token": s.postmark_server_token,
                },
            )
        except httpx.HTTPError as exc:
            raise EmailSendError(f"Postmark connection error: {exc}") from exc
        if res.status_code == 200:
            return res.json().get("MessageID", "")
        permanent = res.status_code == 422  # invalid/inactive recipient etc.
        raise EmailSendError(f"Postmark {res.status_code}: {res.text[:200]}", permanent=permanent)


_PROVIDERS = {"smtp": SMTPProvider, "ses": SESProvider, "postmark": PostmarkProvider}
# Everything a provider reads from its settings. Communities send from their own address
# with their own password, so each set of these gets its own provider.
_KEY_FIELDS = (
    "email_provider",
    "email_from",
    "email_reply_to",
    "smtp_host",
    "smtp_port",
    "smtp_username",
    "smtp_password",
    "smtp_starttls",
    "ses_region",
    "ses_configuration_set",
    "postmark_server_token",
    "postmark_message_stream",
    "postmark_broadcast_stream",
)
_console = ConsoleProvider()  # one for the whole process, so tests can read what was sent
_built: dict[tuple, EmailProvider] = {}
_lock = Lock()


def get_provider() -> EmailProvider:
    """The provider for the current community's mail settings."""
    return provider_for(get_settings())


def provider_for(s: Settings) -> EmailProvider:
    """The provider for these mail settings (e.g. the platform's, for sign-up)."""
    build = _PROVIDERS.get(s.email_provider)
    if build is None:
        return _console
    key = tuple(getattr(s, f) for f in _KEY_FIELDS)
    with _lock:
        if key not in _built:
            _built[key] = build(s)
        return _built[key]
