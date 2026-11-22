"""The finished copy of a submitted form: one PDF with the answers, then each attached
picture and PDF in order. Files that can't go inside a PDF (a Word file, say) are
returned to send alongside it."""

from __future__ import annotations

import io
import logging
import unicodedata
from dataclasses import dataclass

from fpdf import FPDF
from pypdf import PdfReader, PdfWriter

from app.forms import Field, display, visible_fields

log = logging.getLogger(__name__)

IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_SWAPS = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-",
          "—": "-", "…": "...", "•": "*", " ": " "}  # fmt: skip


@dataclass
class Attached:
    field_key: str
    filename: str
    content_type: str
    data: bytes


def _latin1(text: str) -> str:
    """The PDF's built-in fonts cover Latin-1; anything else is spelled as near as we can."""
    text = "".join(_SWAPS.get(c, c) for c in str(text))
    out = []
    for c in text:
        try:
            c.encode("latin-1")
            out.append(c)
        except UnicodeEncodeError:
            plain = unicodedata.normalize("NFKD", c).encode("latin-1", "ignore").decode("latin-1")
            out.append(plain or "?")
    return "".join(out)


class _Doc(FPDF):
    def __init__(self, footer_text: str):
        super().__init__(format="Letter")
        self.footer_text = _latin1(footer_text)
        self.set_auto_page_break(True, margin=18)
        self.set_margins(18, 18, 18)

    def para(self, h: float, value: str) -> None:  # one wrapped paragraph, then a new line
        self.multi_cell(0, h, value, new_x="LMARGIN", new_y="NEXT")

    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", size=8)
        self.set_text_color(120)
        self.cell(0, 6, f"{self.footer_text}   Page {self.page_no()}", align="C")


def build(
    *,
    hoa_name: str,
    title: str,
    reference: str,
    submitted: str,
    submitter: str,
    fields: list[Field],
    answers: dict,
    files: list[Attached],
) -> tuple[bytes, list[Attached]]:
    """(the PDF, files to send separately)."""
    doc = _Doc(f"{hoa_name} - {title} - {reference}")
    doc.add_page()
    doc.set_font("Helvetica", size=10)
    doc.set_text_color(90)
    doc.para(5, _latin1(hoa_name))
    doc.set_text_color(0)
    doc.set_font("Helvetica", "B", 16)
    doc.para(8, _latin1(title))
    doc.set_font("Helvetica", size=10)
    doc.para(5, _latin1(f"{reference}. Submitted {submitted} by {submitter}."))
    doc.ln(4)

    by_field: dict[str, list[Attached]] = {}
    for f in files:
        by_field.setdefault(f.field_key, []).append(f)
    for f in visible_fields(fields, answers):
        if f.type == "section":
            doc.ln(3)
            doc.set_font("Helvetica", "B", 12)
            doc.para(6, _latin1(f.label))
            if f.help:
                doc.set_font("Helvetica", size=9)
                doc.para(4.5, _latin1(f.help))
            doc.ln(1)
            continue
        doc.set_font("Helvetica", "B", 9)
        doc.para(5, _latin1(f.label))
        doc.set_font("Helvetica", size=10)
        if f.type == "file":
            names = [a.filename for a in by_field.get(f.key, [])]
            value = "; ".join(names) + " (attached)" if names else "None"
        elif f.type == "signature":
            value = answers.get(f.key)
            value = f"{value} (typed by the owner as their signature)" if value else ""
        else:
            value = display(f, answers.get(f.key))
        doc.para(5, _latin1(value or "-"))
        doc.ln(1.5)

    separate: list[Attached] = []
    pdfs: list[Attached] = []
    for a in files:
        if a.content_type in IMAGE_TYPES:
            try:
                doc.add_page()
                doc.set_font("Helvetica", size=9)
                doc.para(5, _latin1(f"Attached: {a.filename}"))
                doc.image(io.BytesIO(a.data), x=18, w=doc.epw, keep_aspect_ratio=True,
                          h=doc.eph - 10)  # fmt: skip
            except Exception:  # an image Pillow can't read goes separately
                log.warning("couldn't put %s in the PDF", a.content_type)
                separate.append(a)
        elif a.content_type == "application/pdf":
            pdfs.append(a)
        else:
            separate.append(a)

    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(bytes(doc.output()))))
    for a in pdfs:
        try:
            reader = PdfReader(io.BytesIO(a.data))
            if reader.is_encrypted:
                raise ValueError("encrypted")
            writer.append(reader)
        except Exception:
            separate.append(a)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), separate
