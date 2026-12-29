"""Communities: one HOA's rows never reach another's people, pages, answers or emails."""

from __future__ import annotations

import contextvars
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

from app import db as app_db
from app import main as app_main
from app import tenancy
from app.models import Community, Document, User
from app.permissions import Role
from app.rag.retrieval import retrieve
from app.security.passwords import hash_password
from app.services import blasts, chat
from app.services import documents as doc_service
from app.tenancy import CommunityOwned, NoCommunity, WrongCommunity, for_community
from tests import test_chat
from tests.conftest import PASSWORD, Client

OTHER = 2
OTHER_POOL = "Pool rules. The lagoon pool opens at 6 AM. Guests swim free on Sundays."


@pytest.fixture
def other(db):
    """A second community with its own admin, homeowner and pool rules."""
    db.add(Community(id=OTHER, slug="other"))
    db.commit()
    with for_community(OTHER):
        s = app_db.session_factory()()
        admin = _person(s, Role.ADMIN, "admin@example.com")
        _person(s, Role.HOMEOWNER, "owner@example.com")
        _doc(s, admin, "Pool rules", OTHER_POOL, ["board", "management", "homeowner"])
        s.close()


def _person(s, role, email):
    user = User(
        email=email,
        full_name=role.label,
        role=role.value,
        password_hash=hash_password(PASSWORD),
    )
    s.add(user)
    s.commit()
    return user


def _doc(s, uploader, title, body, roles):
    doc = doc_service.create_document(
        s,
        uploader=uploader,
        title=title,
        description="",
        filename=f"{title}.txt",
        data=body.encode(),
        declared_type="text/plain",
        roles=roles,
    )
    s.commit()
    return doc


@pytest.fixture
def ours(db, make_user):
    """The first community: the same emails, and the board minutes and pool rules."""
    admin = make_user(Role.ADMIN, "admin@example.com")
    make_user(Role.HOMEOWNER, "owner@example.com")
    make_user(Role.BOARD, "board@example.com")
    _doc(db, admin, "Executive minutes", test_chat.BOARD_SECRET, ["board"])
    _doc(db, admin, "Pool rules", test_chat.POOL, ["board", "management", "homeowner"])


def _in_other(fn):
    with for_community(OTHER):
        s = app_db.session_factory()()
        try:
            return fn(s)
        finally:
            s.close()


# --- The ORM layer ---------------------------------------------------------------


def test_every_query_sees_only_its_own_community(db, ours, other):
    assert db.scalar(select(func.count(User.id))) == 3
    assert _in_other(lambda s: s.scalar(select(func.count(User.id)))) == 2
    titles = _in_other(lambda s: sorted(s.scalars(select(Document.title))))
    assert titles == ["Pool rules"]
    # Fetching another community's row by its id finds nothing.
    their_doc = _in_other(lambda s: s.scalar(select(Document.id)))
    assert db.get(Document, their_doc) is None
    # Joins are scoped too, on every table in them.
    joined = (
        select(func.count()).select_from(Document).join(User, Document.uploaded_by_id == User.id)
    )
    assert db.scalar(joined) == 2


def test_the_same_email_can_belong_to_two_communities(db, ours, other):
    emails = _in_other(lambda s: sorted(s.scalars(select(User.email))))
    assert "owner@example.com" in emails
    assert db.scalar(select(func.count(User.id)).where(User.email == "owner@example.com")) == 1


def test_no_community_means_no_query():
    def run():
        s = app_db.session_factory()()
        try:
            s.scalar(select(func.count(User.id)))
        finally:
            s.close()

    with pytest.raises(NoCommunity):
        contextvars.Context().run(run)


def test_rows_cannot_be_written_into_another_community(db, other):
    db.add(User(email="x@example.com", role="homeowner", community_id=OTHER))
    with pytest.raises(WrongCommunity):
        db.flush()
    db.rollback()


def test_a_session_stays_in_the_community_it_began_in(db, ours, other):
    db.scalar(select(func.count(User.id)))
    with for_community(OTHER), pytest.raises(WrongCommunity):
        db.scalar(select(func.count(User.id)))


# --- Hunter, the web and email -----------------------------------------------------


def test_retrieval_and_answers_use_only_the_communitys_documents(db, ours, other, monkeypatch):
    def ask(s):
        owner = s.scalar(select(User).where(User.role == "homeowner"))
        sources = retrieve(s, owner, "When does the pool open?")
        recorder = test_chat.RecordingLLM()
        monkeypatch.setattr(chat, "get_llm", lambda: recorder)
        from app.models import Conversation

        conv = Conversation(user_id=owner.id, title="Pool")
        s.add(conv)
        s.flush()
        chat.ask(s, owner, conv, "When does the pool open?")
        return sources, recorder.calls

    sources, calls = _in_other(ask)
    assert sources and all("lagoon" in src.text for src in sources)
    sent = " ".join(src.text for call in calls for src in call["sources"])
    assert "lagoon" in sent
    assert "10 AM" not in sent and "Lot 7" not in sent


def _client_in(community_id, monkeypatch):
    monkeypatch.setattr(app_main, "community_for", lambda scope: community_id)
    c = Client(app_main.create_app())
    c.__enter__()
    return c


def test_a_sign_in_belongs_to_one_community(db, ours, other, monkeypatch):
    c = _client_in(OTHER, monkeypatch)
    c.login("owner@example.com")
    page = c.get("/documents").text
    assert "Pool rules" in page
    # The same browser, now at the first community, isn't signed in there.
    monkeypatch.setattr(app_main, "community_for", lambda scope: tenancy.DEFAULT_COMMUNITY_ID)
    assert c.get("/documents", follow_redirects=False).status_code in (302, 303, 307)
    c.__exit__(None, None, None)


def test_announcements_reach_only_the_communitys_people(db, ours, other):
    board = db.scalar(select(User).where(User.role == "board"))
    people = blasts.recipients(db, ["homeowner", "admin", "board"], official=True)
    assert {p.id for p in people} == {u.id for u in db.scalars(select(User))}
    blast = blasts.create_draft(
        db, author=board, subject="Hi", body="Hello", roles=["homeowner"], official=True
    )
    assert blasts.queue_blast(db, blast, board) == 1
    db.commit()
    from app.models import EmailMessage

    assert db.scalar(select(func.count(EmailMessage.id))) == 1  # our one homeowner
    assert _in_other(lambda s: s.scalar(select(func.count(EmailMessage.id)))) == 0


# --- The Postgres backstop ---------------------------------------------------------


# The migrations that turn on row security, each for the tables it lists.
SECURED_BY = (
    "0009_communities",
    "0011_document_stores",
    "0012_amenities_table",
    "0013_online_forms",
    "0014_duty_suggestions",
    "0015_document_taxonomy",
    "0018_board_offices",
    "0020_events",
    "0022_hunter_notes",
    "0024_board_email_index",
    "0026_inbox_skips",
    "0027_duty_instances",
    "0029_setup_answers",
    "0030_stored_files",
    "0031_community_billing",
    "0036_head_starts",
    "0037_access_tokens",
    "0038_oauth",
    "0039_polls",
    "0042_board_meetings",
    "0044_management_feedback",
    "0045_automations",
    "0050_occurrence_files",
    "0051_finance_review",
    "0057_reports_and_findings",
    "0060_report_publishing",
    "0062_finding_context",
    "0067_reading_guides",
)


def _migration(name="0009_communities"):
    path = Path(__file__).resolve().parent.parent / f"migrations/versions/{name}.py"
    spec = importlib.util.spec_from_file_location(f"m{name[:4]}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _secured_tables() -> list[str]:
    return [t for name in SECURED_BY for t in _migration(name).TABLES]


def test_row_security_covers_every_community_table():
    owned = {
        m.class_.__tablename__
        for m in app_db.Base.registry.mappers
        if issubclass(m.class_, CommunityOwned)
    }
    assert owned == set(_secured_tables())
    assert {_migration(n).POLICY for n in SECURED_BY} == {_migration().POLICY}


@pytest.fixture
def row_security(db):
    engine = app_db.get_engine()
    if engine.dialect.name != "postgresql":
        pytest.skip("row-level security is Postgres only")
    m = _migration()
    with engine.begin() as conn:
        conn.execute(text("DROP ROLE IF EXISTS hoa_app_test"))
        conn.execute(text("CREATE ROLE hoa_app_test"))
        conn.execute(text("GRANT ALL ON ALL TABLES IN SCHEMA public TO hoa_app_test"))
        conn.execute(text("GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO hoa_app_test"))
        for table in _secured_tables():
            conn.execute(text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
            conn.execute(
                text(
                    f"CREATE POLICY community_isolation ON {table} "
                    f"USING ({m.POLICY}) WITH CHECK ({m.POLICY})"
                )
            )
    yield engine
    with engine.begin() as conn:
        conn.execute(text("DROP OWNED BY hoa_app_test"))
        conn.execute(text("DROP ROLE hoa_app_test"))


def _raw(engine, community, sql):
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL ROLE hoa_app_test"))
        if community is not None:
            conn.execute(
                text("SELECT set_config('app.community_id', :c, true)"), {"c": str(community)}
            )
        return conn.execute(text(sql)).scalar()


def test_postgres_hides_other_communities_even_from_raw_sql(ours, other, row_security):
    assert _raw(row_security, 1, "SELECT count(*) FROM users") == 3
    assert _raw(row_security, OTHER, "SELECT count(*) FROM users") == 2
    assert _raw(row_security, OTHER, "SELECT count(*) FROM document_chunks") > 0
    assert (
        _raw(row_security, OTHER, "SELECT count(*) FROM document_chunks WHERE text LIKE '%Lot 7%'")
        == 0
    )
    assert _raw(row_security, None, "SELECT count(*) FROM users") == 0  # unset: nothing
    with pytest.raises(Exception, match="row-level security"):
        _raw(
            row_security,
            1,
            "INSERT INTO users (community_id, email, full_name, role, is_active, "
            "email_opt_out_announcements, unit, created_at) "
            "VALUES (2, 'y@example.com', '', 'homeowner', true, false, '', now())",
        )


def test_the_app_tells_postgres_its_community(db, ours, row_security):
    if db.get_bind().dialect.name != "postgresql":
        pytest.skip("Postgres only")
    assert db.scalar(text("SELECT current_setting('app.community_id', true)")) == "1"
