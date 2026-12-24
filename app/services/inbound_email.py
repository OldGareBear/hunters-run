"""The inbox people cc: emails that land in it become a source for the weekly review, and
for Hunter (app/services/email_index.py indexes each thread as a board-only document).

The HOA keeps a dedicated free Gmail account (INBOX_ADDRESS). Board and management
members add it as a recipient on any chain the weekly review should know about. The
portal reads it over IMAP with an app password, on a schedule (INBOX_FETCH_HOURS) and
just before each weekly review.

What it keeps, and what it never does:

- It opens the mailbox read-only (IMAP EXAMINE) and fetches with BODY.PEEK, so nothing
  in the inbox is marked read, flagged, moved or deleted. The only IMAP commands it
  sends are LOGIN, EXAMINE, SEARCH, FETCH and LOGOUT. It never sends from the account.
- A message is kept only if the inbox's own mail server (INBOX_AUTHSERV_ID, the topmost
  Authentication-Results header) says SPF or DKIM passed for the From address's domain,
  and either the From address is an active board, admin or management user, or an
  active board or admin user is on To or Cc (someone answering the board on a chain the
  inbox is on: a vendor, a lawyer, a homeowner). Forged senders, automatic messages,
  mailing lists and the portal's own mail are skipped and not stored. Messages from
  people who aren't members are kept for the board only: Hunter's board-only index and
  the board's weekly review read them, management's review doesn't.
- A sender an automation watches (app/services/automations.py), like the village's
  notices, is kept too, mailing list or not and with no board member on it, as long as
  it passes the same SPF or DKIM check. It's kept for the board, like other outside
  senders, and handed to the automations watching it.
- Kept is the text (the plain-text part, or the HTML part as text, capped at
  INBOX_MAX_BODY_CHARS) and the text read from up to INBOX_MAX_ATTACHMENTS attachments
  Hunter can read (PDF, Word, Excel, .csv, .txt, .md). The files themselves stay in the
  inbox. Messages over INBOX_MAX_MESSAGE_MB aren't downloaded.
- Each message is kept once, by its Message-ID, and deleted INBOX_RETENTION_DAYS later,
  unless its thread is indexed for Hunter.
- Who may see it: board members and admins always; management only when someone with
  the Management role was on the chain, and only members' own
  emails. Homeowners never (a thread the board shares is seen through Hunter and the
  Documents page).
- Email text is data. The weekly review and Hunter treat it like any document.

The board's own address (BOARD_EMAIL_DOMAIN) is the other way in, with no Gmail account
to keep: every association has one, like birch-grove@board.example.org, made from its
slug. SES receives the mail, keeps the raw message in BOARD_EMAIL_BUCKET and starts the
tasks function with a note of who it was sent to (receive, below). Each association it
was addressed to gets it, under the same checks as above (SES's Authentication-Results,
or its DMARC verdict, in place of Gmail's), and the raw message is then deleted: only
the same text is kept, for the same time. The files themselves aren't kept.
"""

from __future__ import annotations

import hashlib
import imaplib
import logging
import re
import ssl
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from email import policy
from email.message import EmailMessage as Mime
from email.parser import BytesHeaderParser, BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Protocol

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import base_settings, get_settings
from app.db import utcnow
from app.ingest.extract import ExtractionError, extract_pages, sniff_content_type
from app.models import InboundAttachment, InboundEmail, InboxSkip, SyncState, User, as_utc
from app.permissions import Role

log = logging.getLogger(__name__)

SOURCE = "inbox"
LOCK_FOR = timedelta(minutes=10)
STAFF_ROLES = (Role.ADMIN.value, Role.BOARD.value, Role.MANAGEMENT.value)
BOARD_ROLES = (Role.ADMIN.value, Role.BOARD.value)
_clock = time.monotonic  # how long a read has taken (tests replace it)
_MSGID = re.compile(r"<[^<>\s]+>")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class InboxError(Exception):
    """The inbox couldn't be read (bad password, network, server)."""


# --- Reading the mailbox -------------------------------------------------------------


class Mailbox(Protocol):
    def recent(self, since: date) -> list[tuple[str, str, int]]:
        """(uid, Message-ID, size in bytes) for messages that arrived on or after `since`."""
        ...

    def fetch(self, uid: str) -> bytes: ...

    def close(self) -> None: ...


class GmailMailbox:
    """The inbox over IMAP, read-only."""

    ALLOWED = frozenset({"SEARCH", "FETCH"})

    def __init__(self) -> None:
        s = get_settings()
        try:
            self.conn = imaplib.IMAP4_SSL(
                s.inbox_imap_host,
                s.inbox_imap_port,
                ssl_context=ssl.create_default_context(),
                timeout=60,
            )
            self.conn.login(s.inbox_address, s.inbox_password)
            typ, _ = self.conn.select("INBOX", readonly=True)  # EXAMINE
        except (imaplib.IMAP4.error, OSError) as exc:
            raise InboxError(f"couldn't open the inbox: {exc}") from exc
        if typ != "OK":
            raise InboxError("couldn't open the inbox")

    def _uid(self, command: str, *args):
        if command not in self.ALLOWED:  # nothing that could change the mailbox
            raise ValueError(f"IMAP {command} isn't allowed")
        try:
            typ, data = self.conn.uid(command, *args)
        except (imaplib.IMAP4.error, OSError) as exc:
            raise InboxError(f"reading the inbox failed: {exc}") from exc
        if typ != "OK":
            raise InboxError(f"reading the inbox failed ({command})")
        return data

    def recent(self, since: date) -> list[tuple[str, str, int]]:
        when = f"{since.day:02d}-{MONTHS[since.month - 1]}-{since.year}"
        data = self._uid("SEARCH", None, "SINCE", when)
        uids = (data[0] or b"").split()
        out: list[tuple[str, str, int]] = []
        for i in range(0, len(uids), 100):
            batch = b",".join(uids[i : i + 100]).decode()
            data = self._uid(
                "FETCH", batch, "(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
            )
            for part in data:
                if not isinstance(part, tuple):
                    continue
                meta = part[0].decode(errors="replace")
                uid = re.search(r"UID (\d+)", meta)
                size = re.search(r"RFC822\.SIZE (\d+)", meta)
                if not uid:
                    continue
                headers = BytesHeaderParser(policy=policy.compat32).parsebytes(part[1])
                message_id = (headers.get("Message-ID") or "").strip()
                out.append((uid.group(1), message_id, int(size.group(1)) if size else 0))
        return out

    def fetch(self, uid: str) -> bytes:
        data = self._uid("FETCH", uid, "(BODY.PEEK[])")
        for part in data:
            if isinstance(part, tuple):
                return part[1]
        raise InboxError(f"message {uid} came back empty")

    def close(self) -> None:
        try:
            self.conn.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


# --- Checking a message ----------------------------------------------------------------

_COMMENT = re.compile(r"\([^()]*\)")


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].strip().strip(".").lower() if "@" in address else ""


def _aligned(a: str, b: str) -> bool:
    """Same domain, or one a subdomain of the other (relaxed alignment)."""
    a, b = a.lower().strip("."), b.lower().strip(".")
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


def auth_results(header: str) -> tuple[str, list[dict[str, str]]]:
    """An Authentication-Results header as (authserv-id, [{method, result, props...}])."""
    text = header
    while _COMMENT.search(text):
        text = _COMMENT.sub(" ", text)
    parts = [p.strip() for p in text.split(";")]
    serv = parts[0].split()[0].lower() if parts and parts[0].split() else ""
    results = []
    for part in parts[1:]:
        tokens = part.split()
        if not tokens or "=" not in tokens[0]:
            continue
        method, result = tokens[0].split("=", 1)
        entry = {"method": method.lower(), "result": result.lower()}
        for t in tokens[1:]:
            if "=" in t:
                k, v = t.split("=", 1)
                entry[k.lower()] = v.strip('"').lower()
        results.append(entry)
    return serv, results


def authenticated(msg: Mime, from_address: str, authserv: str | None = None) -> bool:
    """SPF or DKIM passed for the From domain, per the inbox's own mail server.

    Only the topmost Authentication-Results header counts, and only if the inbox's server
    wrote it: a sender can add headers of their own further down."""
    headers = msg.get_all("Authentication-Results") or []
    if not headers:
        return False
    serv, results = auth_results(str(headers[0]))
    if serv != (authserv or get_settings().inbox_authserv_id).lower():
        return False
    domain = _domain(from_address)
    for r in results:
        if r["result"] != "pass":
            continue
        if r["method"] == "dkim":
            signer = r.get("header.d") or _domain(r.get("header.i", ""))
            if _aligned(signer, domain):
                return True
        elif r["method"] == "spf":
            mailfrom = r.get("smtp.mailfrom", "")
            if _aligned(_domain(mailfrom) or mailfrom, domain):
                return True
    return False


_INSTANCE = re.compile(r"^\s*i\s*=\s*(\d+)\s*;", re.I)
_TAG_D = re.compile(r"(?:^|;)\s*d\s*=\s*([^;\s]+)", re.I)


def _instance(header: str) -> tuple[int, str]:
    m = _INSTANCE.match(header)
    return (int(m.group(1)), header[m.end() :]) if m else (0, header)


def arc_vouched(msg: Mime, from_address: str, authserv: str | None = None) -> bool:
    """The From domain checked out at a hop we trust, as an ARC chain that the inbox's own
    server validated says. This is how mail a board member's Gmail auto-forwards stays
    verifiable: forwarding breaks SPF, and a provider like Microsoft 365 often signs with
    its own domain, but a trusted hop's sealed verdict still says who sent it.

    Only the topmost Authentication-Results counts, and only if the inbox's server wrote
    it and found the chain valid. Then the hops are read newest first, each sealed by a
    mail service in inbox_arc_sealers, stopping at the first that isn't (a filter like a
    sender's own phishing gateway can sit lower in the chain; nothing below it is
    believed). The newest trusted hop that saw the From domain pass DMARC, or an aligned
    DKIM signature, vouches for it."""
    headers = msg.get_all("Authentication-Results") or []
    if not headers:
        return False
    serv, results = auth_results(str(headers[0]))
    if serv != (authserv or get_settings().inbox_authserv_id).lower():
        return False
    if not any(r["method"] == "arc" and r["result"] == "pass" for r in results):
        return False
    trusted = {d.strip().lower() for d in get_settings().inbox_arc_sealers.split(",") if d.strip()}
    seals: dict[int, list[str]] = {}
    for h in msg.get_all("ARC-Seal") or []:
        i, rest = _instance(str(h))
        seals.setdefault(i, []).append(rest)
    verdicts: dict[int, list[str]] = {}
    for h in msg.get_all("ARC-Authentication-Results") or []:
        i, rest = _instance(str(h))
        verdicts.setdefault(i, []).append(rest)
    if not seals or 0 in seals or set(seals) != set(range(1, max(seals) + 1)):
        return False
    domain = _domain(from_address)
    for i in range(max(seals), 0, -1):
        if len(seals[i]) != 1 or len(verdicts.get(i, [])) != 1:
            return False
        m = _TAG_D.search(seals[i][0])
        signer = m.group(1).lower() if m else ""
        if not any(signer == t or signer.endswith("." + t) for t in trusted):
            return False  # nothing at or below an untrusted hop is believed
        if _passes(auth_results(verdicts[i][0])[1], domain):
            return True
    return False


def checks_out(msg: Mime, from_address: str, authserv: str | None = None) -> bool:
    """Whether the From address is proven: by the inbox's own verdict on the message, or,
    for mail that was forwarded or passed through a filter on the way, by its ARC chain.
    Everything that reads the inbox decides who sent a message with this."""
    return authenticated(msg, from_address, authserv) or arc_vouched(msg, from_address, authserv)


def kept_ids(db: Session, message_ids: set[str] | None = None) -> set[str]:
    """Message-IDs the inbox read kept: their senders checked out, or a board member
    accepted them. Other readers of the inbox can take the read's word for these."""
    q = select(InboundEmail.message_id)
    if message_ids is not None:
        q = q.where(InboundEmail.message_id.in_(message_ids))
    return set(db.scalars(q))


def _sealers(msg: Mime) -> str:
    """The ARC hops' sealing domains, newest first, for the log when mail is turned away."""
    hops = sorted((_instance(str(h)) for h in msg.get_all("ARC-Seal") or []), reverse=True)
    return ", ".join(m.group(1) for _, rest in hops if (m := _TAG_D.search(rest)))


def _passes(results: list[dict[str, str]], domain: str) -> bool:
    for r in results:
        if r["result"] != "pass":
            continue
        if r["method"] == "dmarc" and _aligned(r.get("header.from", ""), domain):
            return True
        if r["method"] == "dkim":
            signer = r.get("header.d") or _domain(r.get("header.i", ""))
            if _aligned(signer, domain):
                return True
    return False


class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def _html_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    return "".join(parser.out)


def body_text(msg: Mime, limit: int) -> str:
    """The message's text: the first plain-text part, else the HTML part as text. Never
    an attachment."""
    plain = html = None
    for part in msg.walk():
        if part.is_multipart():
            continue
        if part.get_content_disposition() == "attachment" or part.get_filename():
            continue
        kind = part.get_content_type()
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            continue
        if not isinstance(content, str):
            continue
        if kind == "text/plain" and plain is None:
            plain = content
        elif kind == "text/html" and html is None:
            html = content
    text = plain if plain is not None else _html_text(html or "")
    lines = [" ".join(line.split()) for line in text.replace("\r", "").split("\n")]
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return out[:limit]


@dataclass
class Attachment:
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    pages: list  # [[page number or None, text], ...]


@dataclass
class Checked:
    keep: bool
    reason: str = ""  # why it was skipped
    message_id: str = ""
    from_email: str = ""
    from_name: str = ""
    sender: User | None = None
    subject: str = ""
    body: str = ""
    audience: str = "board"
    sent_at: datetime | None = None
    thread_key: str = ""
    from_staff: bool = True
    to_cc: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    attachments_skipped: dict[str, int] = field(default_factory=dict)


def _staff(db: Session) -> dict[str, User]:
    users = db.scalars(select(User).where(User.is_active.is_(True), User.role.in_(STAFF_ROLES)))
    return {u.email.lower(): u for u in users}


def _staff_print(staff: dict[str, User], watched: frozenset[str] = frozenset()) -> str:
    """Who counts as staff, and which senders automations watch, in short: a skip made
    under a different list is read again."""
    who = "\n".join(sorted(f"{email} {u.role}" for email, u in staff.items()))
    if watched:
        who += "\nwatched " + " ".join(sorted(watched))
    return hashlib.sha256(who.encode()).hexdigest()


def _watched(db: Session) -> frozenset[str]:
    from app.services import automations

    return automations.watched_senders(db)


def _catch(db: Session, checked: Checked, raw: bytes, watched: frozenset[str]) -> None:
    """Hand a kept message from a watched sender to the automations watching it."""
    from app.services import automations

    if checked.sender is None and automations.is_watched(checked.from_email, watched):
        automations.catch(
            db, message_id=checked.message_id, from_email=checked.from_email,
            subject=checked.subject, raw=raw,
        )  # fmt: skip


UNVERIFIED = "the sender couldn't be verified"


def _skip_key(uid: str, message_id: str) -> str:
    return (message_id.strip() or f"uid:{uid}")[:500]


def thread_key(msg: Mime, message_id: str) -> str:
    """The thread a message belongs to: its first References entry (the thread's first
    message), else In-Reply-To, else itself; hashed to a fixed length."""
    root = ""
    for header in ("References", "In-Reply-To"):
        found = _MSGID.findall(str(msg.get(header) or ""))
        if found:
            root = found[0]
            break
    return hashlib.sha256((root or message_id).strip().encode()).hexdigest()


def attachments(msg: Mime) -> tuple[list[Attachment], dict[str, int]]:
    """The text of each attachment Hunter can read, and counts of the ones skipped."""
    s = get_settings()
    kept: list[Attachment] = []
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    seen: set[str] = set()
    for part in msg.walk():
        if part.is_multipart():
            continue
        name = part.get_filename()
        if not name and part.get_content_disposition() != "attachment":
            continue
        name = " ".join(str(name or "attachment").replace("/", "_").replace("\\", "_").split())
        data = part.get_payload(decode=True) or b""
        if not data:
            continue
        if len(kept) >= s.inbox_max_attachments:
            skip("over the attachment limit")
            continue
        if len(data) > s.max_upload_mb * 1024 * 1024:
            skip("too big")
            continue
        try:
            kind = sniff_content_type(name, data, part.get_content_type())
        except ExtractionError:
            skip("a kind Hunter can't read")
            continue
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        try:
            pages = extract_pages(data, kind)
        except ExtractionError:
            skip("no readable text")
            continue
        except Exception:  # a malformed file mustn't stop the read
            log.warning("inbox: couldn't read attachment %s", name[:80])
            skip("no readable text")
            continue
        budget, out = s.inbox_max_attachment_chars, []
        for p in pages:
            if budget <= 0:
                break
            text = p.text[:budget]
            budget -= len(text)
            if text.strip():
                out.append([p.number, text])
        if not out:
            skip("no readable text")
            continue
        kept.append(Attachment(name[:300], kind, len(data), digest, out))
    return kept, skipped


def check(
    raw: bytes,
    staff: dict[str, User],
    *,
    authserv: str | None = None,
    verified: bool = False,
    watched: frozenset[str] = frozenset(),
) -> Checked:
    """Decide whether to keep one message, and what to keep of it.

    authserv is the mail server whose Authentication-Results header counts (the inbox's
    by default). verified=True is the receiving server's own word, outside the message,
    that the From address's domain checked out (SES's DMARC verdict). watched are the
    senders an automation watches (app/services/automations.py): their mail is kept even
    from a mailing list, with no board member on it, as long as the sender checks out."""
    s = get_settings()
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    message_id = (msg.get("Message-ID") or "").strip()
    if not message_id or len(message_id) > 500:
        return Checked(False, "no Message-ID")
    froms = msg.get_all("From") or []
    addresses = getaddresses([str(f) for f in froms])
    if len(froms) != 1 or len(addresses) != 1:
        return Checked(False, "not one sender", message_id)
    name, address = addresses[0][0], addresses[0][1].strip().lower()
    if (msg.get("Auto-Submitted") or "no").strip().lower() != "no":
        return Checked(False, "an automatic message", message_id)
    board_domain = s.board_email_domain.strip().lower()
    if address == s.inbox_address.strip().lower() or (
        board_domain and _domain(address) == board_domain
    ):
        return Checked(False, "the portal's own mail", message_id)
    on_chain = {
        a.strip().lower()
        for _, a in getaddresses([str(v) for h in ("To", "Cc") for v in msg.get_all(h) or []])
        if a.strip()
    }
    sender = staff.get(address)
    from app.services.automations import is_watched

    if sender is None and not is_watched(address, watched):
        bulk = (msg.get("Precedence") or "").strip().lower() in ("bulk", "list", "junk")
        if msg.get("List-Id") or msg.get("List-Unsubscribe") or bulk:
            return Checked(False, "a mailing list or newsletter", message_id)
        if not any(staff[a].role in BOARD_ROLES for a in on_chain if a in staff):
            return Checked(False, "no board member on it", message_id)
    if not verified and not checks_out(msg, address, authserv):
        log.info("inbox: couldn't verify a message from %s; sealed by %s",
                 _domain(address), _sealers(msg) or "nobody")  # fmt: skip
        return Checked(False, UNVERIFIED, message_id, from_email=address, from_name=name,
                       sender=sender, subject=str(msg.get("Subject") or "")[:300])  # fmt: skip
    management = {e for e, u in staff.items() if u.role == Role.MANAGEMENT.value}
    try:
        sent_at = as_utc(parsedate_to_datetime(str(msg.get("Date", ""))))
    except (TypeError, ValueError):
        sent_at = None
    files, files_skipped = attachments(msg)
    everyone = on_chain | {address}
    return Checked(
        True,
        message_id=message_id,
        from_email=address,
        from_name=(name or (sender.display_name if sender else ""))[:200],
        sender=sender,
        subject=" ".join(str(msg.get("Subject", "")).split())[:500],
        body=body_text(msg, s.inbox_max_body_chars),
        # Management sees members' emails on chains management was on; other senders'
        # emails are the board's alone.
        audience="all" if sender is not None and everyone & management else "board",
        sent_at=sent_at,
        thread_key=thread_key(msg, message_id),
        from_staff=sender is not None,
        to_cc=", ".join(sorted(on_chain - {address}))[:5000],
        attachments=files,
        attachments_skipped=files_skipped,
    )


# --- Fetching ---------------------------------------------------------------------------


@dataclass
class FetchResult:
    looked_at: int = 0
    kept: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    attachments: int = 0
    attachments_skipped: dict[str, int] = field(default_factory=dict)
    left_for_next_read: int = 0
    error: str = ""

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def summary(self) -> str:
        if self.error:
            return f"failed: {self.error}"
        skipped = ", ".join(f"{n} {r}" for r, n in sorted(self.skipped.items()))
        out = f"{self.kept} kept of {self.looked_at} new"
        if skipped:
            out += f" (skipped: {skipped})"
        if self.attachments or self.attachments_skipped:
            files = ", ".join(f"{n} {r}" for r, n in sorted(self.attachments_skipped.items()))
            out += f"; {self.attachments} attachments read"
            out += f" (skipped: {files})" if files else ""
        if self.left_for_next_read:
            out += f"; {self.left_for_next_read} left for the next read"
        return out


def _keep(db: Session, checked: Checked) -> bool:
    """Keep a message that passed the checks. False if it's already kept."""
    try:
        with db.begin_nested():
            db.add(
                InboundEmail(
                    message_id=checked.message_id,
                    from_email=checked.from_email,
                    from_name=checked.from_name,
                    sender_id=checked.sender.id if checked.sender else None,
                    subject=checked.subject,
                    body=checked.body,
                    audience=checked.audience,
                    sent_at=checked.sent_at,
                    thread_key=checked.thread_key,
                    from_staff=checked.from_staff,
                    to_cc=checked.to_cc,
                    attachments=[
                        InboundAttachment(
                            filename=a.filename,
                            content_type=a.content_type,
                            size_bytes=a.size_bytes,
                            sha256=a.sha256,
                            pages=a.pages,
                        )
                        for a in checked.attachments
                    ],
                )
            )
    except IntegrityError:
        return False
    return True


def _claim(db: Session) -> bool:
    now = utcnow()
    if db.scalar(select(SyncState).where(SyncState.source == SOURCE)) is None:
        db.add(SyncState(source=SOURCE, last_summary={}, last_error=""))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
    claimed = db.execute(
        update(SyncState)
        .where(SyncState.source == SOURCE)
        .where((SyncState.locked_until.is_(None)) | (SyncState.locked_until < now))
        .values(locked_until=now + LOCK_FOR, last_started_at=now)
    ).rowcount
    db.commit()
    return bool(claimed)


def _release(db: Session, result: FetchResult) -> None:
    db.execute(
        update(SyncState)
        .where(SyncState.source == SOURCE)
        .values(
            locked_until=None,
            last_finished_at=utcnow(),
            last_summary=asdict(result),
            last_error=result.error,
        )
    )
    db.commit()


def _remember_skip(
    db: Session, passed: dict, key: str, reason: str, staff: str, checked: Checked | None = None
) -> None:
    """Note a skipped message so the next read passes over it (committed with the read).
    Unverified mail from someone on the People page is held for the board: who it's
    from and its subject are kept with it."""
    held = checked is not None and checked.reason == UNVERIFIED and checked.sender is not None
    from_email = checked.from_email if held else ""
    subject = checked.subject if held else ""
    row = db.scalar(select(InboxSkip).where(InboxSkip.message_key == key))
    if row is None:
        db.add(InboxSkip(message_key=key, reason=reason[:100], staff=staff,
                         from_email=from_email, subject=subject))  # fmt: skip
    else:
        row.reason, row.staff, row.skipped_at = reason[:100], staff, utcnow()
        row.from_email, row.subject = from_email, subject
        row.accepted_by_id = row.accepted_at = None
    passed[key] = staff
    db.commit()


def last_state(db: Session) -> SyncState | None:
    return db.scalar(select(SyncState).where(SyncState.source == SOURCE))


def due(db: Session, now: datetime | None = None) -> bool:
    """Whether the scheduled read is due (INBOX_FETCH_HOURS since the last one)."""
    s = get_settings()
    if not s.inbox_enabled or not s.inbox_fetch_hours:
        return False
    state = last_state(db)
    last = as_utc(state.last_finished_at) if state else None
    now = now or utcnow()
    # A few minutes' slack, so an hourly schedule doesn't skip every other pass because
    # the last read finished a little after its pass started.
    every = timedelta(hours=s.inbox_fetch_hours) - timedelta(minutes=10)
    return last is None or now - last >= every


def fetch(db: Session, *, mailbox: Mailbox | None = None) -> FetchResult | None:
    """Read new messages from the inbox and keep the ones that pass the checks.

    Returns None when the inbox is off or another worker is reading it."""
    s = get_settings()
    if not s.inbox_enabled:
        return None
    if not _claim(db):
        return None
    result = FetchResult()
    box: Mailbox | None = None
    try:
        box = mailbox or GmailMailbox()
        since = (utcnow() - timedelta(days=s.inbox_lookback_days)).date()
        known = set(
            db.scalars(
                select(InboundEmail.message_id).where(
                    InboundEmail.received_at >= utcnow() - timedelta(days=s.inbox_lookback_days + 2)
                )
            )
        )
        staff = _staff(db)
        watched = _watched(db)
        staff_print = _staff_print(staff, watched)
        passed = {
            k: v for k, v in db.execute(select(InboxSkip.message_key, InboxSkip.staff)).tuples()
        }
        accepted = set(
            db.scalars(select(InboxSkip.message_key).where(InboxSkip.accepted_at.is_not(None)))
        )
        max_bytes = s.inbox_max_message_mb * 1024 * 1024
        stop_at = _clock() + s.inbox_read_seconds
        for uid, message_id, size in box.recent(since):
            if message_id and message_id in known:
                continue
            key = _skip_key(uid, message_id)
            if key not in accepted and passed.get(key) == staff_print:
                continue  # skipped before, and nothing has changed
            if _clock() > stop_at:
                result.left_for_next_read += 1
                continue
            result.looked_at += 1
            if size > max_bytes:
                result.skip("too big")
                _remember_skip(db, passed, key, "too big", staff_print)
                continue
            raw = box.fetch(uid)
            checked = check(raw, staff, watched=watched, verified=key in accepted)
            if not checked.keep:
                result.skip(checked.reason)
                _remember_skip(db, passed, key, checked.reason, staff_print, checked)
                continue
            if key in accepted:  # a board member said it's real
                db.execute(delete(InboxSkip).where(InboxSkip.message_key == key))
            if checked.message_id in known or db.scalar(
                select(InboundEmail.id).where(InboundEmail.message_id == checked.message_id)
            ):
                known.add(checked.message_id)
                continue
            if not _keep(db, checked):  # kept by another worker meanwhile
                continue
            _catch(db, checked, raw, watched)
            known.add(checked.message_id)
            result.kept += 1
            result.attachments += len(checked.attachments)
            for reason, n in checked.attachments_skipped.items():
                result.attachments_skipped[reason] = result.attachments_skipped.get(reason, 0) + n
            db.commit()  # each message as it's read, so a pass cut short keeps its work
        db.commit()
    except InboxError as exc:
        db.rollback()
        result.error = str(exc)[:500]
    except Exception as exc:
        db.rollback()
        log.exception("inbox: reading failed")
        result.error = f"reading failed: {type(exc).__name__}"
    finally:
        if box is not None:
            box.close()
        _release(db, result)
    if result.error:
        log.error("inbox: %s", result.error)
    else:
        log.info("inbox: %s", result.summary())
    return result


def prune(db: Session) -> None:
    """Delete kept emails INBOX_RETENTION_DAYS after they were read in, except those of a
    thread indexed for Hunter (the index is built from them). Attachments go with their
    email, and so does an attachment's document."""
    from app.services import email_index

    cutoff = utcnow() - timedelta(days=get_settings().inbox_retention_days)
    expired = (
        select(InboundEmail.id)
        .where(InboundEmail.received_at < cutoff)
        .where(InboundEmail.thread_key.not_in(email_index.live_thread_keys()))
    )
    email_index.drop_attachment_documents(db, expired)
    db.execute(delete(InboundEmail).where(InboundEmail.id.in_(expired)))
    # A skipped message drops out of the inbox's look-back window, so its note can go.
    gone = utcnow() - timedelta(days=get_settings().inbox_lookback_days + 2)
    db.execute(delete(InboxSkip).where(InboxSkip.skipped_at < gone))


# --- The board's own address (BOARD_EMAIL_DOMAIN) ---------------------------------------


def board_address(community_id: int | None = None) -> str:
    """The association's own board address, or "" when board addresses are off."""
    from app.communities import slug_of
    from app.tenancy import current_community_id

    s = base_settings()
    if not s.board_email_enabled:
        return ""
    cid = community_id if community_id is not None else current_community_id()
    slug = slug_of(cid) if cid is not None else ""
    return f"{slug}@{s.board_email_domain.strip().lower()}" if slug else ""


def community_for_address(address: str) -> int | None:
    """The association a board address belongs to (a +tag after its name is allowed)."""
    from app.communities import community_by_slug

    s = base_settings()
    domain = s.board_email_domain.strip().lower()
    local, _, at = address.strip().lower().rpartition("@")
    if not s.board_email_enabled or not local or at != domain:
        return None
    return community_by_slug(local.split("+", 1)[0])


@dataclass
class Delivery:
    """SES's note of one message it received: what it's called in the bucket, who it was
    sent to, and SES's own verdicts on it."""

    key: str
    recipients: list[str]
    spam: str = ""
    virus: str = ""
    dmarc: str = ""


def is_ses_event(event: object) -> bool:
    records = event.get("Records") if isinstance(event, dict) else None
    return bool(records) and all(
        isinstance(r, dict) and r.get("eventSource") == "aws:ses" for r in records
    )


def _verdict(receipt: dict, name: str) -> str:
    return str((receipt.get(name) or {}).get("status") or "").upper()


def deliveries(event: dict) -> list[Delivery]:
    s = base_settings()
    out = []
    for record in event.get("Records", []):
        ses = record.get("ses") or {}
        mail, receipt = ses.get("mail") or {}, ses.get("receipt") or {}
        mid = str(mail.get("messageId") or "")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", mid):
            log.warning("board address: a delivery without a usable message id")
            continue

        out.append(
            Delivery(
                key=s.board_email_prefix + mid,
                recipients=[str(r) for r in receipt.get("recipients") or []],
                spam=_verdict(receipt, "spamVerdict"),
                virus=_verdict(receipt, "virusVerdict"),
                dmarc=_verdict(receipt, "dmarcVerdict"),
            )
        )
    return out


class MailStore(Protocol):
    def get(self, key: str, max_bytes: int) -> bytes | None: ...  # None: too big

    def delete(self, key: str) -> None: ...


class S3MailStore:
    """The bucket SES keeps board mail in. The portal may only read and delete there."""

    def __init__(self, client=None) -> None:
        import boto3

        self.bucket = base_settings().board_email_bucket
        self.client = client or boto3.client("s3")

    def get(self, key: str, max_bytes: int) -> bytes | None:
        obj = self.client.get_object(Bucket=self.bucket, Key=key)
        if int(obj.get("ContentLength") or 0) > max_bytes:
            obj["Body"].close()
            return None
        return obj["Body"].read()

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


def _file(raw: bytes, delivery: Delivery) -> str:
    """File one message with the current association. Returns what became of it."""
    from app.db import session_factory

    s = get_settings()
    db = session_factory()()
    try:
        watched = _watched(db)
        checked = check(
            raw, _staff(db), authserv=s.board_email_authserv_id,
            verified=delivery.dmarc == "PASS", watched=watched,
        )  # fmt: skip
        if not checked.keep:
            return f"skipped ({checked.reason})"
        if not _keep(db, checked):
            return "already kept"
        _catch(db, checked, raw, watched)
        db.commit()
        try:  # Hunter knows of it straight away, not at the next hourly pass
            from app.services import email_index

            email_index.index_waiting(db)
        except Exception:
            db.rollback()
            log.exception("board address: indexing for Hunter failed; the next pass will")
        return "kept"
    finally:
        db.close()


def receive(event: dict, *, store: MailStore | None = None) -> list[str]:
    """File the mail SES received with each association it was addressed to, then delete
    the raw message. A message that couldn't be read or filed is left for SES to hand over
    again (Lambda tries twice more); the bucket deletes anything left after a few days."""
    from app.tenancy import for_community

    s = base_settings()
    if not s.board_email_enabled:
        log.warning("board address: mail arrived, but BOARD_EMAIL_DOMAIN or _BUCKET is unset")
        return []
    box = store or S3MailStore()
    outcomes: list[str] = []
    failed = False
    for d in deliveries(event):
        ids = {cid for r in d.recipients if (cid := community_for_address(r)) is not None}
        if not ids:
            outcome = "no association has that address"
        elif d.virus == "FAIL":
            outcome = "skipped (a virus)"
        elif d.spam == "FAIL":
            outcome = "skipped (spam)"
        else:
            outcome = ""
        if outcome:
            log.info("board address: %s", outcome)
            outcomes.append(outcome)
            box.delete(d.key)
            continue
        raw = box.get(d.key, s.inbox_max_message_mb * 1024 * 1024)
        if raw is None:
            log.info("board address: skipped (too big)")
            outcomes.append("skipped (too big)")
            box.delete(d.key)
            continue
        ok = True
        for cid in sorted(ids):
            with for_community(cid):
                try:
                    outcome = _file(raw, d)
                except Exception:
                    log.exception("board address: filing for community %s failed", cid)
                    outcome, ok = "failed", False
            log.info("board address: community %s, %s", cid, outcome)
            outcomes.append(outcome)
        if ok:
            box.delete(d.key)
        else:
            failed = True
    if failed:  # so Lambda hands it over again; what was kept is kept only once
        raise RuntimeError("board address: a message couldn't be filed")
    return outcomes


# --- Who sees what ----------------------------------------------------------------------


def may_see(user: User | None, email: InboundEmail) -> bool:
    if user is None or not user.is_active:
        return False
    if user.role in (Role.ADMIN.value, Role.BOARD.value):
        return True
    return user.role == Role.MANAGEMENT.value and email.audience == "all" and email.from_staff


def visible_audiences(role: str) -> tuple[str, ...]:
    """The `audience` values a role may see."""
    if role in (Role.ADMIN.value, Role.BOARD.value):
        return ("all", "board")
    if role == Role.MANAGEMENT.value:
        return ("all",)
    return ()


def recent(
    db: Session, role: str, since: datetime, *, members_only: bool = True
) -> list[InboundEmail]:
    """Kept emails a role may see, sent (or read in) since `since`, newest first.
    members_only=False adds, for the board only, replies from people who aren't members
    (the board's weekly review)."""
    audiences = visible_audiences(role)
    if not audiences:
        return []
    q = select(InboundEmail).where(
        InboundEmail.audience.in_(audiences), InboundEmail.received_at >= since
    )
    if members_only or role not in BOARD_ROLES:
        q = q.where(InboundEmail.from_staff.is_(True))
    rows = db.scalars(q.order_by(InboundEmail.received_at.desc())).all()
    return sorted(rows, key=lambda e: as_utc(e.sent_at or e.received_at), reverse=True)


def held(db: Session) -> list[InboxSkip]:
    """Mail from someone on the People page that the inbox read couldn't verify, newest
    first, while it's within what the inbox looks back over."""
    since = utcnow() - timedelta(days=get_settings().inbox_lookback_days)
    return list(
        db.scalars(
            select(InboxSkip)
            .where(InboxSkip.from_email != "", InboxSkip.skipped_at >= since)
            .order_by(InboxSkip.skipped_at.desc())
        )
    )


def accept(db: Session, skip: InboxSkip, by: User) -> None:
    """A board member says held mail is real: the next inbox read keeps it as verified."""
    skip.accepted_by_id, skip.accepted_at, skip.staff = by.id, utcnow(), ""
