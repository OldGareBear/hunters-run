"""The Documents page's folders and years. Every name here is made up."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from app.models import Document, DocumentAccess
from app.permissions import Role
from app.services import doc_folders as df
from app.services import doc_tagging as dt

_n = 0


def _doc(db, path, roles=(Role.BOARD, Role.HOMEOWNER), *, doc_date=None, source="dropbox"):
    global _n
    _n += 1
    name = path.rsplit("/", 1)[-1]
    doc = Document(
        title=name.rsplit(".", 1)[0],
        filename=name,
        content_type="application/pdf",
        size_bytes=1,
        sha256=f"{_n:064d}",
        storage_key=f"folders/{_n}",
        status="ready",
        source=source,
        source_id=None if source == "upload" else f"id:{_n}",
        source_path="" if source == "upload" else path,
        doc_date=doc_date,
        access=[DocumentAccess(role=r.value) for r in roles],
    )
    db.add(doc)
    db.commit()
    return doc


DATES = {
    "Minutes Jan 2029": date(2029, 1, 9),
    "Minutes Mar 2029": date(2029, 3, 13),
    "Minutes Feb 2030": date(2030, 2, 11),
}


def _library(db):
    _doc(db, "/Minutes/2029/Minutes Jan 2029.pdf", doc_date=date(2029, 1, 9))
    _doc(db, "/Minutes/2029/Minutes Mar 2029.pdf", doc_date=date(2029, 3, 13))
    _doc(db, "/Minutes/2030/Minutes Feb 2030.pdf", doc_date=date(2030, 2, 11))
    _doc(db, "/Minutes/Minutes index.pdf")
    _doc(db, "/Rules/Pool rules.pdf")
    _doc(db, "/Board only/Legal/Opinion letter.pdf", roles=(Role.BOARD,))


def test_browsing_folders_shows_only_what_they_can_see(client_for, db):
    _library(db)
    owner = client_for(Role.HOMEOWNER, "h@example.com")
    page = owner.get("/documents").text
    assert ">Minutes</a>" in page and ">Rules</a>" in page
    assert "Board only" not in page
    assert "4 documents" in page  # Minutes and its year folders
    assert "Minutes Jan 2029" not in page  # documents stay in their folders

    page = owner.get("/documents?folder=Minutes").text
    assert page.index(">2030</a>") < page.index(">2029</a>")  # newest year first
    assert "Minutes index" in page and "Minutes Feb 2030" not in page
    assert 'href="/documents">All folders</a>' in page

    page = owner.get("/documents?folder=Minutes/2029").text
    assert page.index("Minutes Mar 2029") < page.index("Minutes Jan 2029")
    assert 'href="/documents?folder=Minutes">Minutes</a>' in page

    # A folder that holds nothing of theirs doesn't open, and doesn't say why.
    resp = owner.get("/documents?folder=Board only/Legal", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/documents"

    board = client_for(Role.BOARD, "b@example.com")
    assert "Opinion letter" in board.get("/documents?folder=Board only/Legal").text


def test_a_kind_is_shown_across_folders_by_year(client_for, db):
    _library(db)
    dt.sort_waiting(db, use_model=False)
    for doc in db.query(Document):  # the dates the sorting would have read from the files
        doc.doc_date = DATES.get(doc.title)
    db.commit()
    owner = client_for(Role.HOMEOWNER, "h@example.com")
    page = owner.get("/documents?category=meetings.minutes").text
    assert 'scope="rowgroup">2030<' in page and 'scope="rowgroup">2029<' in page
    assert page.index(">2030<") < page.index("Minutes Feb 2030") < page.index(">2029<")
    assert "In Minutes/2029" in page
    assert 'class="folders"' not in page


def test_one_year_needs_no_year_heading(client_for, db):
    _doc(db, "/Minutes/2029/Minutes Jan 2029.pdf", doc_date=date(2029, 1, 9))
    _doc(db, "/Minutes/2029/Minutes Mar 2029.pdf", doc_date=date(2029, 3, 13))
    owner = client_for(Role.HOMEOWNER, "h@example.com")
    assert "rowgroup" not in owner.get("/documents?folder=Minutes/2029").text


def test_folders_start_under_the_stores_root_and_uploads_get_their_own(db):
    a = _doc(db, "/Shared/Board Docs/Minutes/2029/a.pdf")
    b = _doc(db, "/shared/board docs/Rules/b.pdf")  # Dropbox paths ignore case
    up = _doc(db, "/c.pdf", source="upload")
    store = SimpleNamespace(key="dropbox", root="/Shared/Board Docs", name="Dropbox")

    where = df.paths([a, b], [store])
    assert where == {a.id: ("Minutes", "2029"), b.id: ("Rules",)}

    where = df.paths([a, b, up], [store])
    assert where[a.id] == ("Dropbox", "Minutes", "2029")
    assert where[up.id] == (df.UPLOADED,)
    assert df.paths([up], [store]) == {up.id: ()}


def test_years_fall_back_to_when_a_document_was_added(db):
    dated = _doc(db, "/x/Budget.pdf", doc_date=date(2020, 6, 1))
    undated = _doc(db, "/x/Notes.pdf")
    years = df.by_year([dated, undated])
    assert [y for y, _ in years] == [undated.created_at.year, 2020]
