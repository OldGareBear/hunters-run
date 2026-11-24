"""Older editions of a document: Hunter answers from the newest, keeps the old for history."""

from __future__ import annotations

from sqlalchemy import select

from app.models import Document
from app.permissions import Role
from app.rag.retrieval import retrieve
from app.services import doc_tagging
from app.services import documents as doc_service
from app.services import editions as ed

OLD = "Management contact. Questions go to Acme Property Services, extension 100."
NEW = "Management contact. Questions go to Birch Community Management, extension 200."


def _doc(db, admin, title, text, roles=("homeowner", "board", "management")):
    doc = doc_service.create_document(
        db,
        uploader=admin,
        title=title,
        description="",
        filename=f"{title}.txt",
        data=text.encode(),
        declared_type="text/plain",
        roles=list(roles),
    )
    db.commit()
    return doc


def test_family_key_and_year():
    assert ed.family_key("Community Handbook, 2020.pdf") == "community handbook"
    assert ed.family_key("Community_Handbook_2026") == "community handbook"
    assert ed.family_key("Pool Rules (revised March 2024) v2") == "pool rules"
    assert ed.family_key("Pool rules - final copy") == "pool rules"
    doc = Document(title="Rules 2019-2021", filename="r.pdf", source_path="")
    assert ed.edition_year(doc) == 2021
    doc = Document(title="Rules", filename="r.pdf", source_path="/2018/Rules.pdf")
    assert ed.edition_year(doc) == 2018
    assert ed.edition_year(Document(title="Rules", filename="r.pdf", source_path="")) is None


def test_about_history():
    assert ed.about_history("When did the fence rule go into effect?")
    assert ed.about_history("What did the handbook say in 2020?")
    assert ed.about_history("How have the pool hours changed?")
    assert not ed.about_history("Who do I call about a leak?")


def test_newest_edition_wins_and_old_is_labelled(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    old = _doc(db, admin, "Community Handbook, 2020", OLD)
    new = _doc(db, admin, "Community_Handbook_2026", NEW)

    found = ed.editions(db, owner)
    assert found[old.id].current_id == new.id and not found[old.id].is_current
    assert found[new.id].is_current

    sources = retrieve(db, owner, "Who is the management contact?", min_score=-1)
    assert sources[0].document_id == new.id
    old_source = next(s for s in sources if s.document_id == old.id)
    assert "older 2020 edition, replaced by the 2026 edition" in old_source.label
    assert old_source.title == "Community Handbook, 2020"  # citations keep the plain title
    assert "[current edition, 2026]" in sources[0].label


def test_history_questions_keep_old_editions_in_play(db, make_user, monkeypatch):
    admin = make_user(Role.ADMIN, "admin@example.com")
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    old = _doc(db, admin, "Community Handbook, 2020", OLD + " Acme Acme Acme.")
    _doc(db, admin, "Community_Handbook_2026", NEW)
    q = "Who was the management contact before? Acme?"
    sources = retrieve(db, owner, q, min_score=-1)
    assert sources[0].document_id == old.id  # not pushed down: the question is history


def test_same_year_copies_and_series_are_not_editions(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    pdf = _doc(db, admin, "Board Handbook", "Board duties.")
    docx = _doc(db, admin, "Board Handbook - Master Copy", "Board duties.")
    m1 = _doc(db, admin, "Board meeting 2025", "Minutes.")
    m2 = _doc(db, admin, "Board meeting 2026", "Minutes.")
    _doc(db, admin, "Meeting minutes 2025", "Minutes.")  # by title, before it's sorted
    _doc(db, admin, "Meeting minutes 2026", "Minutes.")
    for doc in (m1, m2):
        doc_tagging.set_by_hand(db, doc, ["meetings.minutes"], admin, doc_date=None)
    db.commit()
    found = ed.editions(db)
    assert found == {}
    assert pdf.id and docx.id


def test_document_page_points_to_the_current_edition(client_for, db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    old = _doc(db, admin, "Community Handbook, 2020", OLD)
    new = _doc(db, admin, "Community_Handbook_2026", NEW)
    owner = client_for(Role.HOMEOWNER, "o@example.com")
    page = owner.get(f"/documents/{old.id}").text
    assert "This is the 2020 edition" in page and f'href="/documents/{new.id}"' in page
    assert "Current edition (2026)" in owner.get(f"/documents/{new.id}").text
    assert db.scalar(select(Document).where(Document.id == new.id)) is not None
