"""Older editions of a document: Hunter answers from the newest, keeps the old for history."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select

from app.models import Document
from app.permissions import Role
from app.rag import retrieval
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
    assert old.id not in {s.document_id for s in sources}  # replaced, and new is here
    sources = retrieve(db, owner, "Who was the management contact before?", min_score=-1)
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


# Long enough to compare: the same rules in two editions, worded alike.
BODY = " ".join(
    f"Rule {i}: residents keep the {w} area tidy and report any {w} problem to the office."
    for i, w in enumerate(["pool", "lawn", "trash", "parking", "fence", "porch", "dock"] * 4)
)
OTHER = " ".join(
    f"Section {i}: the board meets in {m} to review the {m} budget and reserve study."
    for i, m in enumerate(["January", "April", "July", "October"] * 6)
)


def test_year_from_the_documents_own_words():
    assert ed.year_in_text(["Homeowners Manual\nRevised March 2022\nWelcome"], latest=2027) == 2022
    assert ed.year_in_text(["The 2019 Edition of the manual"], latest=2027) == 2019
    # Adopted long ago, revised since: the latest such year.
    assert ed.year_in_text(["Adopted 1998. Amended June 4, 2021."], latest=2027) == 2021
    # Nothing that says so: the latest year on the first page, but not one in the future.
    assert ed.year_in_text(["Fees for 2023, rising in 2035"], latest=2027) == 2023
    assert ed.year_in_text(["No dates here"], latest=2027) is None


def test_fingerprints_tell_editions_from_documents_on_the_same_subject():
    a = ed.fingerprint([BODY + " Questions go to Acme."])
    b = ed.fingerprint(["New layout. " + BODY + " Questions go to Birch."])
    assert ed.shared(a, b) > 0.6
    assert ed.shared(a, ed.fingerprint([OTHER])) == 0
    assert ed.fingerprint(["Too short to compare."]) == []


def test_editions_found_by_their_text_whatever_they_are_called(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    old = _doc(db, admin, "Community Homeowners Manual", "Revised 2022. " + BODY + " " + OLD)
    new = _doc(db, admin, "Community_Handbook_2026", BODY + " " + NEW)
    other = _doc(db, admin, "Board Procedures", "Effective 2024. " + OTHER)
    assert old.text_year == 2022 and old.fingerprint

    found = ed.editions(db, owner)
    assert found[old.id].current_id == new.id and not found[old.id].is_current
    assert other.id not in found

    sources = retrieve(db, owner, "Who was the management contact before?", min_score=-1)
    labels = {s.document_id: s.label for s in sources}
    assert "older 2022 edition, replaced by the 2026 edition" in labels[old.id]
    if other.id in labels:
        assert labels[other.id].endswith("[dated 2024]")


def test_a_date_set_by_hand_wins(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    old = _doc(db, admin, "Community Homeowners Manual", BODY + " " + OLD)
    new = _doc(db, admin, "Community_Handbook_2026", BODY + " " + NEW)
    assert ed.editions(db) == {}  # the manual gives no year, so it's left alone
    doc_tagging.set_by_hand(db, old, ["governance.rules"], admin, doc_date=date(2022, 5, 1))
    db.commit()
    found = ed.editions(db)
    assert found[old.id].year == 2022 and found[new.id].is_current


def test_documents_indexed_before_fingerprints_are_read_by_the_worker(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    doc = _doc(db, admin, "Community Homeowners Manual", "Revised 2022. " + BODY)
    doc.fingerprint, doc.text_year = None, None
    db.commit()
    assert ed.fill_missing(db) == 1
    db.commit()
    db.expire_all()
    doc = db.get(Document, doc.id)
    assert doc.fingerprint and doc.text_year == 2022
    assert ed.fill_missing(db) == 0


DEFINED = (
    'Managing agent. References to "the Managing Agent" throughout this \nhandbook mean: '
    "Birch Community Management, extension 200. " + "Filler about other things. " * 60
)
USES = "Deck colors. Decks are stained grey. Check with the Managing Agent before you paint."


def test_older_edition_dropped_when_the_current_one_is_found(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    old = _doc(db, admin, "Community Handbook, 2020", OLD)
    new = _doc(db, admin, "Community_Handbook_2026", NEW)
    sources = retrieve(db, owner, "Who is the management contact?", min_score=-1)
    assert {s.document_id for s in sources} == {new.id}
    # When the current edition isn't among the results, the older one still answers.
    found = ed.editions(db, owner)
    rows = [(object(), old, 1.0)]
    assert retrieval._without_replaced(rows, found) == rows
    assert retrieval._without_replaced(rows + [(object(), new, 0.5)], found)[0][1] is new


def test_defined_terms_found():
    assert retrieval.defined_terms(DEFINED) == ["Managing Agent"]
    assert retrieval.defined_terms("“Common Areas” shall mean the parts...") == ["Common Areas"]
    assert retrieval.defined_terms('"Home" shall mean a unit.') == []  # one word: too common


def test_a_passage_brings_its_documents_definition(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    doc = _doc(db, admin, "Community Handbook", DEFINED + "\n\n" + USES * 3)
    _doc(db, admin, "Old notes", "Acme Property Services is the managing agent for decks.")
    sources = retrieve(db, owner, "What color can I stain my deck?", min_score=-1, rewrite=False)
    texts = [s.text for s in sources if s.document_id == doc.id]
    assert any("Birch Community Management" in t for t in texts)
    assert any("Deck colors" in t for t in texts)
