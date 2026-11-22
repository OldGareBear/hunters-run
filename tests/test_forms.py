# ruff: noqa: E501  (form definitions read better on one line)
"""Online forms: building them, drafts with files, and submitting a finished PDF."""

from __future__ import annotations

import io
import json

import pytest
from pypdf import PdfReader
from sqlalchemy import func, select

from app.forms import FormError, clean, parse_form, problems, visible_fields
from app.models import EmailAttachment, Form, FormSubmission
from app.permissions import Role
from app.services import forms as svc

SAMPLE = {
    "title": "Exterior change request",
    "description": "Ask before changing the outside of your home.",
    "recipients": ["committee@example.com"],
    "notify_management": True,
    "fields": [
        {"key": "about", "type": "section", "label": "About you"},
        {"key": "name", "type": "text", "label": "Name", "required": True, "prefill": "name"},
        {"key": "email", "type": "email", "label": "Email", "required": True, "prefill": "email"},
        {"key": "project", "type": "checkboxes", "label": "Project",
         "options": ["Deck", "Fence", "Other"], "required": True},
        {"key": "deck_material", "type": "radio", "label": "Deck material", "required": True,
         "options": ["Wood", "Composite"], "show_if": {"field": "project", "value": "Deck"}},
        {"key": "other", "type": "textarea", "label": "Describe it", "required": True,
         "show_if": {"field": "project", "value": "Other"}},
        {"key": "weeks", "type": "number", "label": "Weeks to build"},
        {"key": "insurance", "type": "file", "label": "Proof of insurance", "required": True},
        {"key": "photos", "type": "file", "label": "Photos", "multiple": True},
        {"key": "agree", "type": "checkbox", "label": "I'll follow the approved plan", "required": True},
        {"key": "signature", "type": "signature", "label": "Owner's signature", "required": True},
    ],
}  # fmt: skip


class Data(dict):
    def getlist(self, key):
        v = self.get(key)
        return v if isinstance(v, list) else ([] if v is None else [v])


def png() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 30, 30)).save(out, "PNG")
    return out.getvalue()


def pdf(pages: int = 2) -> bytes:
    from fpdf import FPDF

    doc = FPDF()
    for n in range(pages):
        doc.add_page()
        doc.set_font("Helvetica", size=12)
        doc.cell(0, 10, f"insurance page {n + 1}")
    return bytes(doc.output())


# --- The format -----------------------------------------------------------------------


def test_the_format_round_trips_and_catches_mistakes():
    spec = parse_form(SAMPLE)
    assert parse_form(spec.to_json()).to_json() == spec.to_json()
    bad = [
        ({"fields": [{"key": "a", "type": "text", "label": "A"}] * 2}, "listed twice"),
        ({"fields": [{"key": "a", "type": "radio", "label": "A"}]}, "options"),
        ({"fields": [{"key": "a", "type": "text", "label": "A", "show_if": {"field": "b", "value": "x"}}]}, "above it"),
        ({"fields": [{"key": "a", "type": "radio", "label": "A", "options": ["x"]},
                     {"key": "b", "type": "text", "label": "B", "show_if": {"field": "a", "value": "y"}}]}, "isn't one of"),
        ({"fields": [{"key": "Bad Key", "type": "text", "label": "A"}]}, "keys use"),
        ({"fields": [{"key": "a", "type": "colour", "label": "A"}]}, "type must be"),
        ({"recipients": ["not an address"]}, "isn't an email"),
        ({"surprise": 1}, "unknown setting"),
    ]  # fmt: skip
    for change, message in bad:
        with pytest.raises(FormError, match=message):
            parse_form({"title": "T", "fields": [], **change})


def test_hidden_questions_are_not_required():
    fields = parse_form(SAMPLE).fields
    answers = clean(fields, Data(name="A", email="a@example.com", project=["Fence"], agree="yes",
                                 signature="A Owner", deck_material="Teak"))  # fmt: skip
    assert "deck_material" not in answers  # not an option
    keys = {f.key for f in visible_fields(fields, answers)}
    assert "deck_material" not in keys and "other" not in keys
    assert problems(fields, answers, {"insurance": 1}) == {}
    answers["project"] = ["Deck"]
    assert problems(fields, answers, {}) == {
        "deck_material": "Fill this in.",
        "insurance": "Attach a file.",
    }


# --- Building -------------------------------------------------------------------------


def test_board_builds_a_form_and_turns_it_on(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    r = board.post_form("/admin/forms", {"slug": "fence", "title": "Fence request"})
    assert r.status_code == 303
    form = db.scalar(select(Form).where(Form.slug == "fence"))
    assert not form.enabled
    # Can't turn on with no questions.
    board.post_form(f"/admin/forms/{form.id}/settings", {"title": "Fence request", "enabled": "1"})
    db.refresh(form)
    assert not form.enabled
    board.post_form(
        f"/admin/forms/{form.id}/fields",
        {"type": "radio", "label": "Fence height?", "options": "4 ft\n6 ft", "required": "1"},
    )
    board.post_form(f"/admin/forms/{form.id}/fields",
                    {"type": "textarea", "label": "Why 6 ft", "show_if_field": "fence_height",
                     "show_if_value": "6 ft"})  # fmt: skip
    board.post_form(f"/admin/forms/{form.id}/fields/why_6_ft", {"action": "up"})
    db.refresh(form)
    assert [f["key"] for f in form.fields] == [
        "fence_height",
        "why_6_ft",
    ]  # can't move above its parent
    board.post_form(
        f"/admin/forms/{form.id}/settings",
        {"title": "Fence request", "recipients": "arb@example.com", "enabled": "1"},
    )
    db.refresh(form)
    assert form.enabled and form.recipients == ["arb@example.com"]
    assert board.get(f"/admin/forms/{form.id}").status_code == 200
    assert "Fence height?" in board.get("/forms/fence/preview").text
    exported = board.get(f"/admin/forms/{form.id}/export").json()
    assert exported["fields"][1]["show_if"] == {"field": "fence_height", "value": "6 ft"}


def test_import_a_whole_form(client_for, db):
    board = client_for(Role.BOARD, "board@example.com")
    board.post_form("/admin/forms", {"slug": "exterior", "data": json.dumps(SAMPLE)})
    form = db.scalar(select(Form).where(Form.slug == "exterior"))
    assert form.title == SAMPLE["title"] and len(form.fields) == len(SAMPLE["fields"])
    bad = board.post_form("/admin/forms", {"slug": "x", "data": '{"title": "X", "fields": [{}]}'})
    assert bad.status_code == 303 and db.scalar(select(Form).where(Form.slug == "x")) is None


def test_only_the_board_and_admins_build_forms(client_for):
    for role in (Role.HOMEOWNER, Role.MANAGEMENT):
        c = client_for(role, f"{role.value}@example.com")
        assert c.get("/admin/forms").status_code in (403, 404)


# --- Filling in -----------------------------------------------------------------------


@pytest.fixture
def live_form(db):
    form = svc.create(db, slug="exterior", data=SAMPLE)
    form.enabled = True
    db.commit()
    return form


def test_draft_submit_and_the_emailed_pdf(client_for, db, live_form, make_user, outbox):
    make_user(Role.MANAGEMENT, "manager@example.com")
    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    r = owner.post_form("/forms/exterior/start")
    sub_url = r.headers["location"]
    page = owner.get(sub_url)
    assert 'value="owner@example.com"' in page.text  # filled in from the account

    # Save a draft with a file, then come back to it.
    r = owner.post_form(sub_url, {"action": "save", "name": "Pat Owner", "email": "owner@example.com",
                                  "project": ["Deck"]},
                        files=[("insurance", ("policy.pdf", pdf(), "application/pdf"))])  # fmt: skip
    assert r.status_code == 303
    sub = db.scalar(select(FormSubmission))
    assert sub.status == "draft" and [f.filename for f in sub.files] == ["policy.pdf"]
    assert "policy.pdf" in owner.get(sub_url).text

    # Submitting with answers missing keeps the draft and says what's needed.
    r = owner.post_form(sub_url, {"action": "submit", "name": "Pat Owner",
                                  "email": "owner@example.com", "project": ["Deck"]})  # fmt: skip
    assert r.status_code == 400 and "Fill this in." in r.text and "Tick this box." in r.text
    db.refresh(sub)
    assert sub.status == "draft" and len(sub.files) == 1

    r = owner.post_form(
        sub_url,
        {"action": "submit", "name": "Pat Owner", "email": "owner@example.com",
         "project": ["Deck"], "deck_material": "Composite", "weeks": "3", "agree": "yes",
         "signature": "Pat Owner"},
        files=[("photos", ("front.png", png(), "image/png")),
               ("photos", ("plan.docx", b"PK-not-really-a-docx", "application/octet-stream"))],
    )  # fmt: skip
    assert r.status_code == 303, r.text
    db.refresh(sub)
    assert sub.status == "submitted" and sub.title == SAMPLE["title"]
    assert sub.sent_to == "committee@example.com, manager@example.com, office@management.example"

    to_board, copy = outbox[-2], outbox[-1]
    assert to_board.to == sub.sent_to and to_board.reply_to == "owner@example.com"
    assert copy.to == "owner@example.com"
    names = [a[0] for a in to_board.attachments]
    assert names == [f"EXTERIOR-{sub.id} Exterior change request.pdf", "plan.docx"]
    finished = PdfReader(io.BytesIO(to_board.attachments[0][2]))
    text = "".join(p.extract_text() for p in finished.pages)
    assert "Composite" in text and "Pat Owner (typed by the owner as their signature)" in text
    assert "insurance page 2" in text  # the attached PDF is inside
    assert len(finished.pages) >= 4  # answers, the photo, two insurance pages
    # Attachments are dropped once the emails have gone.
    assert db.scalar(select(func.count()).select_from(EmailAttachment)) == 0

    # The submission can't be changed, and the person and the board can read it.
    assert owner.post_form(sub_url, {"action": "save"}).status_code == 404
    assert "Composite" in owner.get(sub_url).text
    board = client_for(Role.BOARD, "board@example.com")
    assert "Composite" in board.get(sub_url).text
    assert board.get(f"{sub_url}/pdf").headers["content-type"] == "application/pdf"
    other = client_for(Role.HOMEOWNER, "other@example.com")
    assert other.get(sub_url).status_code == 404


def test_drafts_are_private_and_can_be_deleted(client_for, db, live_form):
    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    sub_url = owner.post_form("/forms/exterior/start").headers["location"]
    assert owner.post_form("/forms/exterior/start").headers["location"] == sub_url  # same draft
    board = client_for(Role.BOARD, "board@example.com")
    assert board.get(sub_url).status_code == 404  # a draft is only its owner's
    owner.post_form(sub_url, {"action": "delete"})
    assert db.scalar(select(func.count()).select_from(FormSubmission)) == 0


def test_file_limits(client_for, db, live_form, monkeypatch):
    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    sub_url = owner.post_form("/forms/exterior/start").headers["location"]
    monkeypatch.setattr(svc, "MAX_FILE", 1000)
    r = owner.post_form(sub_url, {"action": "save"},
                        files=[("insurance", ("big.pdf", b"x" * 2000, "application/pdf")),
                               ("photos", ("run.exe", b"MZ", "application/octet-stream"))])  # fmt: skip
    assert r.status_code == 400 and "over 8 MB" in r.text and "attach a PDF" in r.text
    assert db.scalar(select(FormSubmission)).files == []


def test_a_form_that_is_off_takes_no_submissions(client_for, db, live_form):
    owner = client_for(Role.HOMEOWNER, "owner@example.com")
    sub_url = owner.post_form("/forms/exterior/start").headers["location"]
    live_form.enabled = False
    db.commit()
    r = owner.post_form(sub_url, {"action": "submit"})
    assert r.status_code == 400 and "taking submissions" in r.text
    assert owner.post_form("/forms/exterior/start").status_code == 404
