"""Each association's own board address: SES keeps the mail, the portal files it with the
association it was sent to and deletes it."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app import db as app_db
from app import lambda_handler
from app.communities import clear_cache as clear_community_cache
from app.config import base_settings
from app.models import Community, InboundEmail, User
from app.permissions import Role
from app.security.passwords import hash_password
from app.services import inbound_email as ie
from app.tenancy import for_community
from tests.conftest import PASSWORD
from tests.test_inbound_email import _raw

DOMAIN = "board.acme.example"
SES = "amazonses.com"
OTHER = 2


@pytest.fixture(autouse=True)
def board_on(monkeypatch):
    s = base_settings()
    monkeypatch.setattr(s, "board_email_domain", DOMAIN)
    monkeypatch.setattr(s, "board_email_bucket", "acme-board-email")
    monkeypatch.setattr(s, "inbox_address", "")  # no Gmail inbox: the address alone
    clear_community_cache()
    yield
    clear_community_cache()


@pytest.fixture
def pat(make_user):
    return make_user(Role.BOARD, "pat@board.example", name="Pat")


@pytest.fixture
def birch(db):
    """A second association, Birch, with its own board member."""
    db.add(Community(id=OTHER, slug="birch"))
    db.commit()
    clear_community_cache()
    with for_community(OTHER):
        s = app_db.session_factory()()
        s.add(
            User(
                email="lee@birch.example",
                full_name="Lee",
                role=Role.BOARD.value,
                password_hash=hash_password(PASSWORD),
            )
        )
        s.commit()
        s.close()
    return OTHER


class FakeStore:
    def __init__(self, mail: dict[str, bytes]):
        self.mail = dict(mail)
        self.deleted: list[str] = []

    def get(self, key, max_bytes):
        raw = self.mail[key]
        return None if len(raw) > max_bytes else raw

    def delete(self, key):
        self.deleted.append(key)
        self.mail.pop(key, None)


def _ses_auth(domain: str, *, dkim="pass", spf="pass") -> str:
    return (
        f"{SES}; spf={spf} (spfCheck: domain of {domain} designates 192.0.2.1 as permitted "
        f"sender) client-ip=192.0.2.1; envelope-from=x@{domain}; helo=mail.{domain}; "
        f"dkim={dkim} header.i=@{domain}; dmarc=pass header.from={domain};"
    )


def _mail(sender="pat@board.example", *, to=f"default@{DOMAIN}", **kw) -> bytes:
    kw.setdefault("auth", _ses_auth(sender.split("@")[1]))
    return _raw(sender, to=to, **kw)


def _event(*records) -> dict:
    return {"Records": list(records)}


def _record(mid, recipients, *, spam="PASS", virus="PASS", dmarc="PASS") -> dict:
    return {
        "eventSource": "aws:ses",
        "eventVersion": "1.0",
        "ses": {
            "mail": {"messageId": mid, "source": "x@board.example", "destination": recipients},
            "receipt": {
                "recipients": recipients,
                "spamVerdict": {"status": spam},
                "virusVerdict": {"status": virus},
                "dmarcVerdict": {"status": dmarc},
                "action": {"type": "Lambda", "invocationType": "Event"},
            },
        },
    }


def _kept(community_id: int) -> list[InboundEmail]:
    with for_community(community_id):
        s = app_db.session_factory()()
        try:
            return list(s.scalars(select(InboundEmail).order_by(InboundEmail.id)))
        finally:
            s.close()


# --- addresses ----------------------------------------------------------------------


def test_each_association_has_its_own_address(birch):
    assert ie.board_address(1) == f"default@{DOMAIN}"
    assert ie.board_address(OTHER) == f"birch@{DOMAIN}"
    assert ie.community_for_address(f"Birch@{DOMAIN.upper()}") == OTHER
    assert ie.community_for_address(f"birch+roof@{DOMAIN}") == OTHER
    assert ie.community_for_address(f"nobody@{DOMAIN}") is None
    assert ie.community_for_address("birch@board.other.example") is None
    assert ie.community_for_address(f"birch@x.{DOMAIN}") is None


def test_no_address_without_both_settings(monkeypatch):
    monkeypatch.setattr(base_settings(), "board_email_bucket", "")
    assert ie.board_address(1) == "" and ie.community_for_address(f"default@{DOMAIN}") is None
    assert ie.receive(_event(_record("m1", [f"default@{DOMAIN}"])), store=FakeStore({})) == []


def test_the_inbox_and_setup_pages_show_the_address(client_for):
    board = client_for(Role.BOARD, "b@board.example")
    page = board.get("/inbox").text
    assert f"default@{DOMAIN}" in page and "Gmail last read" not in page
    admin = client_for(Role.ADMIN, "a@board.example")
    assert f"default@{DOMAIN}" in admin.get("/setup").text


# --- receiving ----------------------------------------------------------------------


def test_mail_is_filed_with_the_association_it_was_sent_to_then_deleted(pat, birch):
    store = FakeStore(
        {
            "mail/m1": _mail(to=f"default@{DOMAIN}"),
            "mail/m2": _mail("lee@birch.example", to=f"birch+roof@{DOMAIN}", subject="Roof"),
        }
    )
    event = _event(_record("m1", [f"default@{DOMAIN}"]), _record("m2", [f"birch+roof@{DOMAIN}"]))
    assert ie.receive(event, store=store) == ["kept", "kept"]
    assert store.deleted == ["mail/m1", "mail/m2"] and store.mail == {}
    assert [e.subject for e in _kept(1)] == ["Pool contract"]
    assert [e.subject for e in _kept(OTHER)] == ["Roof"]


def test_one_message_to_two_associations_is_filed_with_each(pat, birch):
    raw = _mail(to=f"default@{DOMAIN}", cc=f"birch@{DOMAIN}, lee@birch.example")
    store = FakeStore({"mail/m1": raw})
    event = _event(_record("m1", [f"default@{DOMAIN}", f"birch@{DOMAIN}"]))
    # Pat is a member of the first; at Birch a board member (Lee) is on it.
    assert ie.receive(event, store=store) == ["kept", "kept"]
    assert len(_kept(1)) == 1 and len(_kept(OTHER)) == 1 and store.deleted == ["mail/m1"]


def test_the_same_rules_as_the_inbox_decide_what_is_kept(pat):
    outsider = _mail("vendor@pools.example", subject="Quote")
    store = FakeStore({"mail/m1": outsider})
    assert ie.receive(_event(_record("m1", [f"default@{DOMAIN}"])), store=store) == [
        "skipped (no board member on it)"
    ]
    assert _kept(1) == [] and store.deleted == ["mail/m1"]


def test_unknown_addresses_viruses_and_spam_are_deleted_unread(pat):
    store = FakeStore({k: _mail() for k in ("mail/a", "mail/b", "mail/c")})
    store.get = None  # never read
    event = _event(
        _record("a", [f"nobody@{DOMAIN}"]),
        _record("b", [f"default@{DOMAIN}"], virus="FAIL"),
        _record("c", [f"default@{DOMAIN}"], spam="FAIL"),
    )
    assert ie.receive(event, store=store) == [
        "no association has that address",
        "skipped (a virus)",
        "skipped (spam)",
    ]
    assert store.deleted == ["mail/a", "mail/b", "mail/c"] and _kept(1) == []


def test_a_message_too_big_is_deleted_unread(pat, monkeypatch):
    monkeypatch.setattr(base_settings(), "inbox_max_message_mb", 0)
    clear_community_cache()
    store = FakeStore({"mail/m1": _mail()})
    assert ie.receive(_event(_record("m1", [f"default@{DOMAIN}"])), store=store) == [
        "skipped (too big)"
    ]
    assert store.deleted == ["mail/m1"] and _kept(1) == []


def test_a_message_handed_over_again_is_kept_once(pat):
    raw = _mail()
    event = _event(_record("m1", [f"default@{DOMAIN}"]))
    assert ie.receive(event, store=FakeStore({"mail/m1": raw})) == ["kept"]
    assert ie.receive(event, store=FakeStore({"mail/m1": raw})) == ["already kept"]
    assert len(_kept(1)) == 1


def test_a_bad_message_id_is_ignored(pat):
    store = FakeStore({})
    assert ie.receive(_event(_record("../etc/passwd", [f"default@{DOMAIN}"])), store=store) == []
    assert store.deleted == []


# --- who sent it --------------------------------------------------------------------


def test_sesss_own_header_counts_and_a_forged_sender_does_not(pat):
    def one(raw, dmarc="FAIL"):
        store = FakeStore({"mail/m": raw})
        return ie.receive(_event(_record("m", [f"default@{DOMAIN}"], dmarc=dmarc)), store=store)

    assert one(_mail()) == ["kept"]  # SES's header: SPF and DKIM passed for the domain
    forged = _mail(subject="Forged", auth=_ses_auth("board.example", dkim="fail", spf="fail"))
    assert one(forged) == ["skipped (the sender couldn't be verified)"]
    gmail_header = _mail(subject="Other server", auth=_ses_auth("board.example").replace(
        SES, "mx.google.com", 1))  # fmt: skip
    assert one(gmail_header) == ["skipped (the sender couldn't be verified)"]
    # SES's DMARC verdict, outside the message, is enough on its own.
    assert one(_mail(subject="No header", auth=False), dmarc="PASS") == ["kept"]


def test_mail_from_a_board_address_is_the_portals_own(pat):
    looped = _mail(f"default@{DOMAIN}", subject="Loop", auth=_ses_auth(DOMAIN))
    store = FakeStore({"mail/m": looped})
    assert ie.receive(_event(_record("m", [f"default@{DOMAIN}"])), store=store) == [
        "skipped (the portal's own mail)"
    ]


def test_a_failure_leaves_the_message_for_another_try(pat, monkeypatch):
    def boom(raw, delivery):
        raise RuntimeError("database down")

    monkeypatch.setattr(ie, "_file", boom)
    store = FakeStore({"mail/m1": _mail()})
    with pytest.raises(RuntimeError):
        ie.receive(_event(_record("m1", [f"default@{DOMAIN}"])), store=store)
    assert store.deleted == [] and "mail/m1" in store.mail


# --- the tasks function -------------------------------------------------------------


def test_the_tasks_function_hands_ses_mail_to_the_portal(monkeypatch):
    seen = []
    monkeypatch.setattr(ie, "receive", lambda event, store=None: seen.append(event) or ["kept"])
    event = _event(_record("m1", [f"default@{DOMAIN}"]))
    assert ie.is_ses_event(event) and not ie.is_ses_event({"Records": [{"eventSource": "x"}]})
    assert not ie.is_ses_event({}) and not ie.is_ses_event([])
    assert lambda_handler.handler(event, None) == {"task": "board-mail", "result": "kept"}
    assert seen == [event]


def test_kept_mail_is_indexed_for_hunter_straight_away(pat):
    store = FakeStore({"mail/m1": _mail()})
    ie.receive(_event(_record("m1", [f"default@{DOMAIN}"])), store=store)
    with for_community(1):
        s = app_db.session_factory()()
        try:
            from app.models import Document
            from app.services.email_index import SOURCE

            assert s.scalar(select(func.count()).where(Document.source == SOURCE)) == 1
        finally:
            s.close()
