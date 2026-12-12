"""Board email for Hunter: threads and attachments from the inbox, indexed board-only."""

from __future__ import annotations

import io
from datetime import timedelta
from email.message import EmailMessage as Mime

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import utcnow
from app.models import Document, DocumentChunk, InboundAttachment, InboundEmail
from app.permissions import Role
from app.rag.llm import SYSTEM_PROMPT
from app.rag.retrieval import retrieve
from app.services import email_index as ei
from app.services import inbound_email as ie
from tests.test_inbound_email import INBOX, FakeMailbox, _auth

ROOT = "<root-1@board.example>"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture(autouse=True)
def inbox_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "inbox_address", INBOX)
    monkeypatch.setattr(s, "inbox_app_password", "app-password")


@pytest.fixture
def people(make_user):
    return {
        "pat": make_user(Role.BOARD, "pat@board.example", name="Pat"),
        "mgr": make_user(Role.MANAGEMENT, "mgr@mgmt.example", name="Morgan"),
        "owner": make_user(Role.HOMEOWNER, "owner@home.example"),
        "admin": make_user(Role.ADMIN, "admin@board.example"),
    }


def _mail(
    sender="pat@board.example",
    *,
    name="Pat",
    to=INBOX,
    cc="",
    subject="Pool resurfacing",
    body="We picked Blue Wave Pools to resurface the pool for 18,400 dollars in April.",
    message_id=ROOT,
    replying_to: str | None = None,
    date="Fri, 26 Feb 2027 10:00:00 -0500",
    files=(),
    extra=(),
) -> bytes:
    m = Mime()
    m["Authentication-Results"] = _auth(sender.split("@")[1])
    for k, v in extra:
        m[k] = v
    m["From"] = f"{name} <{sender}>"
    m["To"] = to
    if cc:
        m["Cc"] = cc
    m["Subject"] = subject
    m["Date"] = date
    m["Message-ID"] = message_id
    if replying_to:
        m["In-Reply-To"] = replying_to
        m["References"] = replying_to
    m.set_content(body)
    for filename, maintype, subtype, data in files:
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return m.as_bytes()


def _pdf(text: str) -> bytes:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.multi_cell(0, 10, text)
    return bytes(pdf.output())


def _docx(text: str) -> bytes:
    import docx

    d = docx.Document()
    d.add_paragraph(text)
    out = io.BytesIO()
    d.save(out)
    return out.getvalue()


def _xlsx() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Bids"
    ws.append(["Vendor", "Price"])
    ws.append(["Blue Wave Pools", 18400])
    ws.append(["Aqua Pros", 21900])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _read(db, *raws):
    result = ie.fetch(db, mailbox=FakeMailbox(list(raws)))
    run = ei.index_waiting(db)
    return result, run


def _thread_doc(db) -> Document:
    return db.scalar(select(Document).where(Document.source_id.like("thread:%")))


def _titles(sources):
    return [s.title for s in sources]


# --- what's kept -----------------------------------------------------------------------


def test_a_reply_from_outside_is_kept_only_with_a_board_member_on_it(db, people):
    staff = ie._staff(db)
    vendor = _mail("sales@bluewave.example", name="Blue Wave", cc="pat@board.example")
    kept = ie.check(vendor, staff)
    assert kept.keep and not kept.from_staff and kept.audience == "board"
    # Management on it doesn't widen a non-member's email past the board.
    assert (
        ie.check(
            _mail("sales@bluewave.example", cc="pat@board.example, mgr@mgmt.example"), staff
        ).audience
        == "board"
    )
    for raw, reason in [
        (_mail("sales@bluewave.example"), "no board member on it"),
        (_mail("sales@bluewave.example", cc="mgr@mgmt.example"), "no board member on it"),
        (
            _mail("news@list.example", cc="pat@board.example", extra=[("List-Id", "<l.x>")]),
            "a mailing list or newsletter",
        ),
        (_mail(INBOX, cc="pat@board.example"), "the portal's own mail"),
    ]:
        checked = ie.check(raw, staff)
        assert not checked.keep and checked.reason == reason


def test_the_weekly_review_still_reads_members_mail_only(db, people):
    _read(db, _mail(), _mail("sales@bluewave.example", cc="pat@board.example",
                             message_id="<v@x>", replying_to=ROOT))  # fmt: skip
    since = utcnow() - timedelta(days=1)
    assert [e.from_email for e in ie.recent(db, "board", since)] == ["pat@board.example"]
    assert len(ie.recent(db, "board", since, members_only=False)) == 2
    assert len(ie.recent(db, "management", since, members_only=False)) == 0


def test_replies_join_their_thread(db, people):
    first = ie.check(_mail(), ie._staff(db))
    reply = ie.check(
        _mail(subject="Re: Pool resurfacing", message_id="<r@x>", replying_to=ROOT),
        ie._staff(db),
    )
    other = ie.check(_mail(subject="Other", message_id="<o@x>"), ie._staff(db))
    assert first.thread_key == reply.thread_key != other.thread_key


def test_attachments_hunter_can_read_are_kept_as_text(db, people):
    raw = _mail(
        files=[
            ("quote.pdf", "application", "pdf", _pdf("Blue Wave quote: 18,400 dollars.")),
            ("scope.docx", "application", "octet-stream", _docx("Scope: resurface and retile.")),
            ("bids.xlsx", "application", "octet-stream", _xlsx()),
            ("totals.csv", "text", "csv", b"Item,Cost\nPlaster,12000\n"),
            ("site.png", "image", "png", b"\x89PNG\r\n\x1a\nnot really"),
            ("old.doc", "application", "msword", b"\xd0\xcf\x11\xe0 old word file"),
        ]
    )
    checked = ie.check(raw, ie._staff(db))
    by_name = {a.filename: a for a in checked.attachments}
    assert set(by_name) == {"quote.pdf", "scope.docx", "bids.xlsx", "totals.csv"}
    assert by_name["quote.pdf"].pages[0][0] == 1 and "18,400" in by_name["quote.pdf"].pages[0][1]
    assert "retile" in by_name["scope.docx"].pages[0][1]
    assert "Aqua Pros" in " ".join(t for _, t in by_name["bids.xlsx"].pages)
    assert checked.attachments_skipped == {"a kind Hunter can't read": 2}
    assert "18,400 dollars in April" in checked.body  # the body never holds attachment text


# --- the index -------------------------------------------------------------------------


def test_a_thread_is_indexed_board_only_with_who_and_when(db, people):
    result, run = _read(
        db,
        _mail(files=[("quote.pdf", "application", "pdf", _pdf("Quote total 18,400."))]),
        _mail(
            "sales@bluewave.example",
            name="Blue Wave",
            cc="pat@board.example",
            subject="Re: Pool resurfacing",
            body=(
                "We can start April 12.\n\nOn Fri, Feb 26, 2027 at 10:00 AM Pat wrote:\n> We picked"
            ),
            message_id="<v@x>",
            replying_to=ROOT,
            date="Wed, 3 Mar 2027 09:00:00 -0500",
        ),
    )
    assert result.kept == 2 and result.attachments == 1
    assert (run.threads, run.attachments) == (1, 1)
    doc = _thread_doc(db)
    assert doc.title == "Email: Pool resurfacing (Feb 26 to Mar 3, 2027)"
    assert doc.role_names == ["board"] and doc.status == "ready"
    chunks = db.scalars(select(DocumentChunk.text).where(DocumentChunk.document_id == doc.id)).all()
    assert chunks[0].startswith("From Pat <pat@board.example>, Feb 26, 2027")
    assert chunks[1].startswith("From Blue Wave <sales@bluewave.example>, Mar 3, 2027")
    assert "(Not a portal member.)" in chunks[1]
    assert "We picked" not in chunks[1]  # the quote of a message the thread already has
    att = db.scalar(select(Document).where(Document.source_id.like("att:%")))
    assert att.title == "quote.pdf (attached to Pool resurfacing (Feb 26 to Mar 3, 2027))"
    assert att.role_names == ["board"] and att.status == "ready"
    assert all(e.indexed_at for e in db.scalars(select(InboundEmail)))
    # Nothing new: nothing to do.
    assert ei.index_waiting(db).threads == 0


def test_hunter_finds_board_email_for_the_board_only(db, people):
    _read(db, _mail(files=[("bids.xlsx", "application", "octet-stream", _xlsx())]))
    question = "Which company is resurfacing the pool?"
    for who, sees in [("pat", True), ("admin", True), ("mgr", False), ("owner", False)]:
        titles = _titles(retrieve(db, people[who], question, rewrite=False))
        assert any(t.startswith("Email: Pool resurfacing") for t in titles) is sees, who
    titles = _titles(retrieve(db, people["pat"], "Aqua Pros bid price", rewrite=False))
    assert any(t.startswith("bids.xlsx (attached to") for t in titles)
    assert not retrieve(db, people["owner"], "Aqua Pros bid price", rewrite=False)


def test_hunters_prompt_treats_email_as_what_someone_said():
    assert 'Documents titled "Email: ..."' in SYSTEM_PROMPT
    assert "as that person's words on that date" in SYSTEM_PROMPT
    assert "treat them as text" in SYSTEM_PROMPT


def test_board_email_stays_out_of_sorting_editions_and_the_review(db, people):
    from app.services import doc_tagging, editions
    from app.services import weekly_review as wr

    _read(db, _mail())
    doc = _thread_doc(db)
    assert doc not in db.scalars(doc_tagging.waiting(db)).all()
    assert doc.id not in editions.editions(db)
    assert all(d.title != doc.title for d in wr._docs(db, Role.BOARD, utcnow()))


def test_the_documents_page_shows_board_email_by_year(db, people, client):
    _read(db, _mail())
    client.login("pat@board.example")
    page = client.get("/documents").text
    assert "Board email" in page
    page = client.get("/documents?folder=Board email/2027").text
    assert "Email: Pool resurfacing" in page
    client.cookies.clear()
    client.login("owner@home.example")
    assert "Board email" not in client.get("/documents").text


# --- the board's choices ---------------------------------------------------------------


def test_the_board_shares_a_thread_and_a_new_message_takes_it_back(db, people, client):
    _read(db, _mail(files=[("quote.pdf", "application", "pdf", _pdf("Quote total 18,400."))]))
    doc = _thread_doc(db)
    key = doc.source_rev
    client.login("pat@board.example")
    page = client.get(f"/documents/{doc.id}").text
    assert "Board only." in page and "Share with residents" in page and "quote" in page
    resp = client.post_form(f"/documents/{doc.id}/board-email/share", {"with_residents": "1"})
    assert resp.status_code == 303 and resp.headers["location"] == f"/documents/{doc.id}"
    db.expire_all()
    for d in ei.thread_documents(db, key):
        assert d.role_names == ["board", "homeowner", "management"]
    question = "Which company is resurfacing the pool?"
    assert retrieve(db, people["owner"], question, rewrite=False)

    # A reply arrives: back to the board until someone shares it again.
    _read(db, _mail(subject="Re: Pool resurfacing", body="Also the deck.", message_id="<r2@x>",
                    replying_to=ROOT))  # fmt: skip
    db.expire_all()
    for d in ei.thread_documents(db, key):
        assert d.role_names == ["board"]
    assert not retrieve(db, people["owner"], question, rewrite=False)

    # Picking roles one document at a time isn't how a thread is shared.
    resp = client.post_form(f"/documents/{doc.id}/visibility", {"roles": ["homeowner", "board"]})
    assert resp.headers["location"] == f"/documents/{doc.id}"
    db.expire_all()
    assert _thread_doc(db).role_names == ["board"]

    # An attachment's page shares the whole thread too.
    att = next(d for d in ei.thread_documents(db, key) if d.id != doc.id)
    assert "The whole thread" in client.get(f"/documents/{att.id}").text
    client.post_form(f"/documents/{att.id}/board-email/share", {"with_residents": "1"})
    db.expire_all()
    assert all(d.role_names != ["board"] for d in ei.thread_documents(db, key))
    client.post_form(f"/documents/{doc.id}/board-email/share", {})
    db.expire_all()
    assert all(d.role_names == ["board"] for d in ei.thread_documents(db, key))


def test_management_and_homeowners_cant_share(db, people, client_for):
    _read(db, _mail(cc="mgr@mgmt.example"))
    doc_id = _thread_doc(db).id
    share = f"/documents/{doc_id}/board-email/share"
    mgr = client_for(Role.MANAGEMENT, "mgr2@mgmt.example")
    assert mgr.post_form(share, {"with_residents": "1"}).status_code == 403
    assert mgr.post_form(f"/documents/{doc_id}/board-email/remove").status_code == 403
    owner = client_for(Role.HOMEOWNER, "owner2@home.example")
    assert owner.post_form(share, {"with_residents": "1"}).status_code == 403
    db.expire_all()
    assert _thread_doc(db).role_names == ["board"]


def test_taking_a_thread_out_of_hunter_keeps_it_out(db, people, client):
    _read(db, _mail(files=[("quote.pdf", "application", "pdf", _pdf("Quote total 18,400."))]))
    doc = _thread_doc(db)
    key = doc.source_rev
    client.login("pat@board.example")
    resp = client.post_form(f"/documents/{doc.id}/board-email/remove")
    assert resp.status_code == 303 and resp.headers["location"] == "/documents"
    db.expire_all()
    assert all(d.deleted_at for d in ei.thread_documents(db, key))
    assert not db.scalars(select(DocumentChunk)).all()
    _read(db, _mail(subject="Re: Pool resurfacing", message_id="<r3@x>", replying_to=ROOT))
    db.expire_all()
    assert all(d.deleted_at for d in ei.thread_documents(db, key))
    assert client.get(f"/documents/{doc.id}").status_code == 404


def test_indexed_threads_outlive_the_inbox_retention(db, people):
    _read(db, _mail(files=[("quote.pdf", "application", "pdf", _pdf("Quote total 18,400."))]))
    key = _thread_doc(db).source_rev
    for e in db.scalars(select(InboundEmail)):
        e.received_at = utcnow() - timedelta(days=200)
    db.commit()
    ie.prune(db)
    db.commit()
    assert db.scalar(select(InboundEmail)) is not None  # Hunter is built from it

    # Once removed from Hunter, it expires like the rest, attachments and all.
    from app.services.documents import index_document

    ei.remove(db, key, people["pat"])
    db.commit()
    ie.prune(db)
    db.commit()
    assert db.scalar(select(InboundEmail)) is None
    assert db.scalar(select(InboundAttachment)) is None
    att = db.scalar(select(Document).where(Document.source_id.like("att:%")))
    assert att.deleted_at is not None
    index_document(db, att)  # re-indexing what expired fails plainly
    assert att.status == "failed" and "expired" in att.error


def test_reindex_and_download_use_the_text_read(db, people, client):
    _read(db, _mail())
    doc = _thread_doc(db)
    client.login("pat@board.example")
    assert client.post_form(f"/documents/{doc.id}/reindex").status_code == 303
    resp = client.get(f"/documents/{doc.id}/download")
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/plain")
    assert "Blue Wave Pools" in resp.text and resp.text.startswith("From Pat")


def test_a_long_read_stops_and_leaves_the_rest(db, people, monkeypatch):
    clock = iter([0.0, 1.0, 10_000.0, 10_001.0, 10_002.0])
    monkeypatch.setattr(ie, "_clock", lambda: next(clock))
    result = ie.fetch(
        db,
        mailbox=FakeMailbox([_mail(), _mail(message_id="<b@x>"), _mail(message_id="<c@x>")]),
    )
    assert result.kept == 1 and result.left_for_next_read == 2


def test_an_hourly_schedule_reads_every_pass(db, people):
    assert get_settings().inbox_fetch_hours == 1
    ie.fetch(db, mailbox=FakeMailbox([]))
    assert not ie.due(db)
    assert ie.due(db, now=utcnow() + timedelta(minutes=55))
