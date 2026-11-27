"""An HOA keeps its documents with us: the portal's own store (app/stores/portal.py)."""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import select

from app.models import Document, DocumentStoreRecord, StoredFile
from app.permissions import Role
from app.services import setup as setup_svc
from app.storage import get_storage
from app.storage.s3 import S3Storage
from app.stores import store_for, store_key
from app.stores.portal import PortalStore, storage_ready


def _add(client, folder, *files):
    return client.post_form(
        "/documents/add",
        {"folder": folder},
        files=[("files", (name, data, "text/markdown")) for name, data in files],
    )


def _docs(db):
    db.expire_all()
    return {
        d.source_path: d for d in db.scalars(select(Document).where(Document.deleted_at.is_(None)))
    }


def test_keeping_documents_here_makes_the_three_folders(client_for, db):
    admin = client_for(Role.ADMIN)
    assert "Keep them here" in admin.get("/setup").text
    resp = admin.post_form("/setup/documents/keep")
    assert resp.status_code == 303 and resp.headers["location"] == "/documents/add"
    record = db.scalar(select(DocumentStoreRecord))
    assert (record.kind, record.name) == ("portal", "Kept with us")
    assert db.scalar(select(setup_svc.SetupAnswer.answer)) == "We'll keep them here, in the portal."
    assert "Your documents are kept here" in admin.get("/setup").text
    admin.post_form("/setup/documents/keep")  # again: still one store
    assert len(db.scalars(select(DocumentStoreRecord)).all()) == 1

    form = admin.get("/documents/add").text
    for folder in ("Board", "Homeowners", "Archive"):
        assert f'value="{folder}"' in form
    # The board adds to its folders; management can't see the board's; homeowners add nothing.
    board_form = client_for(Role.BOARD).get("/documents/add").text
    assert 'value="Board"' in board_form and 'value="Homeowners"' in board_form
    assert client_for(Role.HOMEOWNER).get("/documents/add").status_code == 403


def test_files_kept_here_are_encrypted_read_and_shared_by_folder(client_for, db):
    client_for(Role.ADMIN).post_form("/setup/documents/keep")
    board = client_for(Role.BOARD)
    resp = _add(
        board, "Board", ("Minutes 2026-11-12.md", b"# November\n\nThe board approved the budget.")
    )
    assert resp.status_code == 303, resp.text
    row = db.scalar(select(StoredFile))
    assert row.path_display == "/Board/Minutes 2026-11-12.md" and row.size > 0
    raw = get_storage()._path(row.storage_key).read_bytes()
    assert b"approved the budget" not in raw  # encrypted where it's kept

    doc = _docs(db)["/Board/Minutes 2026-11-12.md"]  # read right away
    assert doc.role_names == ["board", "management"] and doc.status == "ready"
    page = board.get(f"/documents/{doc.id}/download")
    assert page.status_code == 200 and b"approved the budget" in page.content
    assert client_for(Role.HOMEOWNER).get(f"/documents/{doc.id}/download").status_code == 404

    _add(board, "Homeowners", ("Pool rules.md", b"# Pool\n\nThe pool opens at 10."))
    assert _docs(db)["/Homeowners/Pool rules.md"].role_names == [
        "board",
        "homeowner",
        "management",
    ]
    # A taken name gets a numbered one; nothing is replaced.
    _add(board, "Board", ("Minutes 2026-11-12.md", b"# Again"))
    assert "/Board/Minutes 2026-11-12 (1).md" in _docs(db)
    assert len(db.scalars(select(StoredFile)).all()) == 3


def test_a_file_gone_from_the_store_cant_be_read(db):
    record = DocumentStoreRecord(kind="portal", name="Kept with us", config={}, secrets="")
    db.add(record)
    db.commit()
    store = store_for(db, store_key(record.id))
    assert isinstance(store, PortalStore) and store.can_add
    from app.stores import StoreError

    for bad in ("999", "x"):
        try:
            store.download_with_meta(bad)
        except StoreError:
            pass
        else:
            raise AssertionError(bad)
    try:
        store.temporary_link_with_meta("999")
    except StoreError:
        pass


def test_s3_gives_short_lived_links():
    calls = {}

    def presign(op, Params, ExpiresIn):
        calls.update(op=op, params=Params, seconds=ExpiresIn)
        return "https://bucket.example/signed"

    s3 = S3Storage(
        "bucket", "arn:kms", region="us-east-1", prefix="documents/",
        client=SimpleNamespace(generate_presigned_url=presign),
    )  # fmt: skip
    assert s3.link("stores/1/2/abc", 300) == "https://bucket.example/signed"
    assert calls == {
        "op": "get_object",
        "params": {"Bucket": "bucket", "Key": "documents/stores/1/2/abc"},
        "seconds": 300,
    }


def test_keeping_documents_here_waits_for_storage_in_production(monkeypatch):
    from app.config import get_settings

    s = get_settings()
    monkeypatch.setattr(type(s), "is_production", property(lambda self: True))
    monkeypatch.setattr(s, "storage_encryption_key", "")
    assert not storage_ready()
    monkeypatch.setattr(s, "storage_backend", "s3")
    monkeypatch.setattr(s, "s3_bucket", "bucket")
    monkeypatch.setattr(s, "s3_kms_key_id", "arn:kms")
    assert storage_ready()
    monkeypatch.setattr(s, "s3_kms_key_id", "")
    assert not storage_ready()
