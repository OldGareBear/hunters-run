"""Spreadsheets read as rows with their column names. All figures here are made up."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime

import pytest
from openpyxl import Workbook
from sqlalchemy import select

from app.ingest import sheets
from app.ingest.chunk import chunk_pages
from app.ingest.extract import (
    CSV_TYPE,
    XLS_TYPE,
    XLSX_TYPE,
    ExtractionError,
    extract_pages,
    sniff_content_type,
)
from app.models import Document, DocumentChunk
from app.permissions import Role


def budget_xlsx(rows: int = 2) -> bytes:
    book = Workbook()
    ws = book.active
    ws.title = "Budget with notes"
    ws.append(["Sample Community Association"])
    ws.append(["Twelve month statement"])
    ws.append([])
    ws.append(
        [
            None,
            None,
            *[datetime(2030, m, 1) for m in range(1, 13)],
            "Total 2030",
            "Budget 2031",
            "Notes",
        ]
    )
    for cell in ws[4][2:14]:
        cell.number_format = "mmm-yy"
    ws.append(["4000-0000", "INCOME"])
    ws.append(["4100-0000", "Assessments", *[1000.5] * 12, 12006, 12500, "Raised by\nboard vote"])
    for i in range(rows):
        ws.append([f"5{i:03d}-0000", f"Expense line {i}", *[200] * 12, 2400, 2600])
    ws.append([None, "TOTAL EXPENSES", *[400] * 12, 4800, 5200])
    ws.append([None, "Reserve rate", *[None] * 13, 0.035])
    ws.cell(ws.max_row, 16).number_format = "0.0%"
    other = book.create_sheet("Loan")
    other.append(["Lender", "Rate", "Balance"])
    other.append(["Example Bank", 0.05, 250000])
    other["B2"].number_format = "0.00%"
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def texts(data: bytes, ct: str) -> list[str]:
    pages = extract_pages(data, ct)
    assert all(p.number is None for p in pages)  # citations don't say "page N"
    return [p.text for p in pages]


def test_budget_rows_keep_their_column_names():
    data = budget_xlsx()
    assert sniff_content_type("Budget.xlsx", data, None) == XLSX_TYPE
    first, *_, loan = texts(data, XLSX_TYPE)
    assert first.startswith(
        "Sheet: Budget with notes\nSample Community Association\nTwelve month statement\n"
        "Columns: Jan 2030, Feb 2030,"
    )
    assert "INCOME (4000-0000)\n" in first
    assert (
        "Assessments (4100-0000) | Jan 2030: 1,000.50; Feb 2030: 1,000.50;" in first
        and "Total 2030: 12,006; Budget 2031: 12,500; Notes: Raised by board vote" in first
    )
    whole = "\n".join(texts(data, XLSX_TYPE))
    assert "TOTAL EXPENSES | Jan 2030: 400;" in whole
    assert "Reserve rate | Budget 2031: 3.5%" in whole
    assert (
        loan == "Sheet: Loan\nColumns: Lender, Rate, Balance\n"
        "Lender: Example Bank; Rate: 5%; Balance: 250,000"
    )


def test_long_sheet_is_split_and_every_passage_says_what_it_is():
    pages = texts(budget_xlsx(rows=40), XLSX_TYPE)
    budget = [p for p in pages if p.startswith("Sheet: Budget with notes")]
    assert len(budget) > 5
    for page in budget:
        assert "\nColumns: Jan 2030," in page and len(page) <= 1800
    # Each passage is small enough to be one chunk, so its heading stays with it.
    pages_obj = extract_pages(budget_xlsx(rows=40), XLSX_TYPE)
    assert len(chunk_pages(pages_obj)) == len(pages_obj)
    lines = "\n".join(budget)
    assert all(f"Expense line {i} (5{i:03d}-0000) |" in lines for i in range(40))


def test_old_excel_files():
    import xlwt

    book = xlwt.Workbook()
    ws = book.add_sheet("Reserve plan")
    for c, v in enumerate(["Component", "Life", "Cost"]):
        ws.write(0, c, v)
    ws.write(1, 0, "Roof")
    ws.write(1, 1, 25)
    ws.write(1, 2, 18000.25)
    ws.write(2, 0, "Paving")
    ws.write(2, 1, 20)
    ws.write(2, 2, 9000)
    out = io.BytesIO()
    book.save(out)
    data = out.getvalue()
    assert sniff_content_type("Sample reserve plan.xls", data, None) == XLS_TYPE
    assert texts(data, XLS_TYPE) == [
        "Sheet: Reserve plan\nColumns: Component, Life, Cost\n"
        "Component: Roof; Life: 25; Cost: 18,000.25\nComponent: Paving; Life: 20; Cost: 9,000"
    ]


def test_csv_files():
    data = "﻿Week;Monday;Tuesday;Wednesday\nJune 1;Alex;Sam;Pat\n".encode()
    assert sniff_content_type("schedule.csv", data, None) == CSV_TYPE
    assert texts(data, CSV_TYPE) == [
        "Sheet: Sheet\nColumns: Week, Monday, Tuesday, Wednesday\n"
        "Week: June 1; Monday: Alex; Tuesday: Sam; Wednesday: Pat"
    ]
    windows = 'Item,Cost\nCaf\xe9 chairs,"1,200.00"\n'.encode("cp1252")
    assert texts(windows, CSV_TYPE) == [
        "Sheet: Sheet\nColumns: Item, Cost\nItem: Caf\xe9 chairs; Cost: 1,200.00"
    ]


def test_sheet_with_no_table_reads_as_lines():
    book = Workbook()
    book.active.append(["Note to the board"])
    book.active.append(["Review the bids", "before March"])
    out = io.BytesIO()
    book.save(out)
    assert texts(out.getvalue(), XLSX_TYPE) == [
        "Sheet: Sheet\nNote to the board\nReview the bids | before March"
    ]


@pytest.mark.parametrize(
    "name,data",
    [
        ("budget.xlsx", b"not a zip"),
        ("budget.xlsx", b"PK\x03\x04 broken"),
        ("plan.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 broken"),
        ("plan.xls", b"plain text"),
        ("rows.csv", b"\x00\x01\x02binary"),
    ],
)
def test_files_that_arent_spreadsheets_are_refused(name, data):
    with pytest.raises(ExtractionError):
        extract_pages(data, sniff_content_type(name, data, None))


def test_huge_unzipped_workbook_is_refused():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/big.xml", b"0" * (sheets.MAX_UNZIPPED_BYTES + 1))
    with pytest.raises(ExtractionError, match="too big"):
        extract_pages(out.getvalue(), XLSX_TYPE)


def test_uploaded_budget_is_indexed_and_found(client_for, db):
    board = client_for(Role.BOARD)
    resp = board.post_form(
        "/documents",
        {"title": "Budget", "description": "", "roles": ["board"]},
        files={"file": ("Budget.xlsx", io.BytesIO(budget_xlsx()), "application/octet-stream")},
    )
    assert resp.status_code == 303
    doc = db.scalar(select(Document).where(Document.title == "Budget"))
    assert doc.status == "ready" and doc.content_type == XLSX_TYPE and doc.page_count is None
    chunks = db.scalars(select(DocumentChunk).where(DocumentChunk.document_id == doc.id)).all()
    assert any("Assessments (4100-0000) |" in c.text for c in chunks)
    assert all(c.page is None for c in chunks)
