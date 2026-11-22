"""Each community's own mail credentials and document stores, and the jobs that run for all.

Nothing here reaches a real service: Dropbox is faked, mail goes nowhere.
"""

from __future__ import annotations

import sys

import httpx
import pytest
from sqlalchemy import select, text

from app import cli, communities, stores, worker
from app import dropbox as dbx
from app.config import base_settings, get_settings
from app.dropbox import DropboxClient, DropboxError
from app.email import providers
from app.models import Community, Document, DocumentStoreRecord, SyncState
from app.permissions import Role
from app.security.secretbox import SecretsUnavailable, seal, unseal
from app.services import store_sync
from app.stores.base import DocumentStore, StoreFile
from app.tenancy import for_community, require_community
from tests.conftest import Client
from tests.test_dropbox_sync import BOARD_TEXT, POOL_TEXT, FakeDropbox

OAK = "https://oakhill.example.org"
ROLES = '{"Board": ["board"], "Everyone": ["board", "homeowner"]}'


def _cli(*args):
    old = sys.argv
    sys.argv = ["python -m app.cli", *args]
    try:
        cli.main()
    finally:
        sys.argv = old


@pytest.fixture
def oak(db):
    """A second community with its own address and its own mail password."""
    db.add(Community(id=2, slug="oak-hill", name="Oak Hill HOA", settings={"base_url": OAK}))
    db.commit()
    row = db.get(Community, 2)
    row.secrets = seal({"smtp_password": "oak-app-password"}, communities.secrets_context(2))
    row.settings = {**row.settings, "smtp_username": "board@oak.example"}
    db.commit()
    if db.get_bind().dialect.name == "postgresql":  # the id was given, so move the sequence on
        db.execute(text("SELECT setval(pg_get_serial_sequence('communities', 'id'), 2)"))
        db.commit()
    communities.clear_cache()


# --- Secrets and settings ------------------------------------------------------------


def test_secrets_are_sealed_and_bound_to_their_row():
    # Long enough that it can't turn up in the random ciphertext by chance.
    blob = seal({"smtp_password": "plain-app-password"}, "community:2")
    assert "plain-app-password" not in blob
    assert unseal(blob, "community:2") == {"smtp_password": "plain-app-password"}
    with pytest.raises(SecretsUnavailable, match="don't open"):
        unseal(blob, "community:3")  # copied onto another community's row


def test_another_community_never_borrows_the_first_ones_mail_or_contacts(oak):
    first = base_settings()
    assert first.management_notify_emails  # set for the tests
    with for_community(2):
        s = get_settings()
        assert (s.smtp_username, s.smtp_password) == ("board@oak.example", "oak-app-password")
        assert s.management_notify_emails == "" and s.inbox_address == ""
        assert s.email_from == type(s).model_fields["email_from"].get_default()
        assert s.secret_key == first.secret_key  # deployment-wide settings still apply
    assert get_settings().smtp_password == first.smtp_password


def test_each_communitys_mail_goes_through_its_own_account(oak, monkeypatch):
    s = base_settings()
    monkeypatch.setattr(s, "email_provider", "smtp")
    monkeypatch.setattr(s, "smtp_host", "smtp.example.org")
    monkeypatch.setattr(s, "smtp_username", "first@example.org")
    monkeypatch.setattr(s, "smtp_password", "first-password")
    communities.clear_cache()
    first = providers.get_provider()
    with for_community(2):
        theirs = providers.get_provider()
    assert first is not theirs
    assert (first.s.smtp_username, theirs.s.smtp_username) == (
        "first@example.org",
        "board@oak.example",
    )
    assert theirs.s.smtp_password == "oak-app-password"
    assert providers.get_provider() is first  # one provider per account, reused


def test_secrets_are_typed_at_a_prompt(db, oak, monkeypatch):
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: "new-inbox-password")
    _cli(
        "set-community",
        "oak-hill",
        "INBOX_ADDRESS=board@oak.example",
        "--secret",
        "INBOX_APP_PASSWORD",
    )
    row = db.scalar(select(Community).where(Community.slug == "oak-hill"))
    db.refresh(row)
    assert "new-inbox-password" not in row.secrets
    with for_community(2):
        assert get_settings().inbox_password == "new-inbox-password"
        assert get_settings().smtp_password == "oak-app-password"  # kept
    with pytest.raises(SystemExit, match="isn't a secret here"):
        _cli("set-community", "oak-hill", "--secret", "SECRET_KEY")
    with pytest.raises(SystemExit, match="BASE_URL is required"):
        _cli("add-community", "nowhere", "Nowhere")


# --- Document stores ------------------------------------------------------------------


@pytest.fixture
def two_dropboxes(db, oak, monkeypatch):
    """Oak Hill keeps documents in two Dropbox accounts, each with its own token."""
    fakes = {"token-a": FakeDropbox(), "token-b": FakeDropbox()}
    used = []

    def client_for(*, refresh_token, for_request, **_kw):
        used.append(refresh_token)
        return DropboxClient(
            app_key="app-placeholder",
            app_secret="secret-placeholder",
            refresh_token="refresh-placeholder",  # what the fake expects
            transport=httpx.MockTransport(fakes[refresh_token]),
        )

    monkeypatch.setattr(dbx, "client_for", client_for)
    with for_community(2):
        s = _session()
        for name, root, token in (("Board", "/Oak", "token-a"), ("Archive", "/Old", "token-b")):
            rec = DocumentStoreRecord(kind="dropbox", name=name, config={}, secrets="")
            s.add(rec)
            s.flush()
            rec.config = stores.check("dropbox", {"root": root, "folder_roles": ROLES}, {})
            rec.secrets = seal({"refresh_token": token}, stores.secrets_context(rec.id))
        s.commit()
        s.close()
    fakes["used"] = used
    return fakes


def _session():
    from app.db import session_factory

    return session_factory()()


def test_a_community_can_have_several_stores(two_dropboxes, db):
    a = two_dropboxes["token-a"].add("/Oak/Board/Minutes.md", BOARD_TEXT)
    b = two_dropboxes["token-b"].add("/Old/Everyone/Pool.md", POOL_TEXT)
    assert a == b  # the same file id in both accounts: two documents, one per store
    with for_community(2):
        s = _session()
        results = store_sync.sync_all(s)
        assert [(st.name, r.error, len(r.added)) for st, r in results] == [
            ("Board", "", 1),
            ("Archive", "", 1),
        ]
        docs = {d.source_path: d for d in s.scalars(select(Document))}
        assert docs["/Oak/Board/Minutes.md"].role_names == ["board"]
        assert docs["/Old/Everyone/Pool.md"].role_names == ["board", "homeowner"]
        assert {d.source for d in docs.values()} == {"store-1", "store-2"}
        states = s.scalars(select(SyncState.source)).all()
        assert sorted(states) == ["store-1", "store-2"]
        s.close()
    assert set(two_dropboxes["used"]) == {"token-a", "token-b"}
    # None of it is the first community's.
    assert db.scalars(select(Document)).all() == []
    assert stores.stores(db) == []


def test_a_store_serves_its_own_files_to_the_right_people(two_dropboxes, monkeypatch):
    from app import main as app_main

    two_dropboxes["token-a"].add("/Oak/Board/Minutes.md", BOARD_TEXT)
    with for_community(2):
        s = _session()
        store_sync.sync_all(s)
        doc = s.scalar(select(Document))
        from app.models import User
        from app.security.passwords import hash_password
        from tests.conftest import PASSWORD

        for role in (Role.BOARD, Role.HOMEOWNER):
            s.add(
                User(
                    email=f"{role.value}@oak.example",
                    role=role.value,
                    password_hash=hash_password(PASSWORD),
                )
            )
        s.commit()
        doc_id = doc.id
        s.close()
    monkeypatch.setattr(app_main, "community_for", lambda scope: 2)
    board = Client(app_main.create_app())
    board.__enter__()
    board.login("board@oak.example")
    assert board.get(f"/documents/{doc_id}/download").content == BOARD_TEXT
    page = board.get("/documents/upload").text
    assert "Board" in page and "Archive" in page and "/Oak/Board" in page
    owner = Client(app_main.create_app())
    owner.__enter__()
    owner.login("homeowner@oak.example")
    assert owner.get(f"/documents/{doc_id}/download").status_code == 404


def test_only_the_first_community_can_use_the_deployments_dropbox(oak, monkeypatch):
    monkeypatch.setattr(get_settings(), "document_source", "dropbox")
    assert stores.deployment_store() is not None
    with for_community(2):
        assert stores.deployment_store() is None
        with pytest.raises(DropboxError, match="first community only"):
            dbx.get_dropbox()


class MemoryStore(DocumentStore):
    """A whole new kind of store in a few lines: the registry is all it takes."""

    kind, title = "memory", "Memory"
    CONFIG = frozenset({"folder_roles"})
    files: dict[str, tuple[str, bytes]] = {}

    @classmethod
    def from_record(cls, *, key, name, config, secrets):
        from app.config import parse_folder_roles

        return cls(
            key=key, name=name, root="/", folder_roles=parse_folder_roles(config["folder_roles"])
        )

    def _meta(self, fid):
        path, data = self.files[fid]
        return StoreFile(
            fid, path.rsplit("/", 1)[1], path.lower(), path, str(hash(data)), len(data)
        )

    def list_files(self):
        return [self._meta(fid) for fid in self.files]

    def download_with_meta(self, file_id, *, for_request=False):
        return self.files[file_id][1], self._meta(file_id)

    def temporary_link_with_meta(self, file_id):
        return f"https://files.example/{file_id}", self._meta(file_id)


@pytest.fixture
def memory_kind(monkeypatch):
    monkeypatch.setitem(stores._KINDS, "memory", MemoryStore)
    MemoryStore.files = {"m1": ("/Everyone/Rules.md", POOL_TEXT)}
    yield MemoryStore


def test_any_registered_kind_of_store_plugs_in(db, memory_kind):
    with pytest.raises(ValueError, match="no store kind"):
        stores.check("ftp", {}, {})
    rec = DocumentStoreRecord(kind="memory", name="Shelf", config={"folder_roles": ROLES})
    db.add(rec)
    db.commit()
    [(store, result)] = store_sync.sync_all(db)
    assert (store.title, result.added) == ("Memory", ["/Everyone/Rules.md"])
    assert db.scalar(select(Document)).role_names == ["board", "homeowner"]


def test_stores_are_added_from_the_command_line(db, oak, monkeypatch, capsys):
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: "a-refresh-token")
    with pytest.raises(SystemExit, match="REFRESH_TOKEN"):
        _cli(
            "--community",
            "oak-hill",
            "add-store",
            "dropbox",
            "Board",
            "ROOT=/Oak",
            f"FOLDER_ROLES={ROLES}",
        )
    _cli(
        "--community", "oak-hill", "add-store", "dropbox", "Board", "ROOT=/Oak",
        f"FOLDER_ROLES={ROLES}", "--secret", "REFRESH_TOKEN",
    )  # fmt: skip
    assert "Added document store" in capsys.readouterr().out
    with for_community(2):
        s = _session()
        rec = s.scalar(select(DocumentStoreRecord))
        assert "a-refresh-token" not in rec.secrets
        assert stores.build(rec)._client_args["refresh_token"] == "a-refresh-token"
        s.close()
    with pytest.raises(SystemExit, match="unknown group"):
        _cli("--community", "oak-hill", "set-store", str(rec.id), 'FOLDER_ROLES={"X": ["mayor"]}')
    _cli("--community", "oak-hill", "set-store", str(rec.id), "--disable")
    with for_community(2):
        s = _session()
        assert stores.stores(s) == []
        s.close()
    assert stores.stores(db) == []  # never the first community's


# --- Background work -------------------------------------------------------------------


def test_the_worker_runs_for_every_community(oak, memory_kind, monkeypatch):
    seen = []
    monkeypatch.setattr(worker, "deliver_pending", lambda db: seen.append(require_community()) or 1)
    monkeypatch.setattr(worker, "maybe_read_inbox", lambda db: None)
    monkeypatch.setattr(worker, "maybe_run_weekly_review", lambda db, now, force=False: None)
    with for_community(2):
        s = _session()
        s.add(DocumentStoreRecord(kind="memory", name="Shelf", config={"folder_roles": ROLES}))
        s.commit()
        s.close()
    assert worker.run_once(force_sync=True) == 2
    assert seen == [1, 2]
    with for_community(2):
        s = _session()
        assert s.scalar(select(Document)).source == "store-1"
        s.close()
