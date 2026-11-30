"""The draft budget as a spreadsheet, built from its checked lines.

Every figure is a value written by code, totals included, so the file reads the same in
any viewer (an email preview or Dropbox shows a formula's total as blank). Lines whose
last-year figure wasn't found in the budget Hunter read, and large changes, are marked.
"""

from __future__ import annotations

from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MONEY = '"$"#,##0;-"$"#,##0'
PCT = "0.0%"
HEADERS = ("Line", "Last year's budget", "Proposed", "Change", "Change %", "Why", "Check")
WIDTHS = (40, 18, 14, 12, 10, 60, 30)
_MARK = PatternFill("solid", fgColor="FFF2CC")
_BOLD = Font(bold=True)


def filename(data: dict) -> str:
    return f"Draft {data.get('year', '')} budget.xlsx".replace("  ", " ")


def _check(line: dict) -> str:
    notes = []
    if not line.get("found", True):
        notes.append("Last year's figure not found in the budget read")
    if line.get("big"):
        notes.append("Changes by a quarter or more")
    return "; ".join(notes)


def build(data: dict) -> bytes:
    lines, totals = data.get("lines") or [], data.get("totals") or {}
    wb = Workbook()
    ws = wb.active
    ws.title = f"Draft {data.get('year', '')}".strip()[:31]
    ws.append([f"Draft {data.get('year', '')} budget, prepared by Hunter for the board"])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append(["A draft for the board to review and change. Not adopted."])
    ws.append([])
    ws.append(list(HEADERS))
    for cell in ws[ws.max_row]:
        cell.font = _BOLD
    for kind, heading in (("income", "Income"), ("expense", "Expenses")):
        rows = [line for line in lines if line.get("kind") == kind]
        if not rows:
            continue
        ws.append([heading])
        ws.cell(ws.max_row, 1).font = Font(bold=True, size=12)
        sections = [s for s in totals.get("sections", []) if s.get("kind") == kind]
        for sec in sections:
            ws.append([sec["section"]])
            ws.cell(ws.max_row, 1).font = _BOLD
            for line in (r for r in rows if r.get("section") == sec["section"]):
                _row(
                    ws,
                    "  " + line["name"],
                    line["last"],
                    line["proposed"],
                    line.get("basis", ""),
                    _check(line),
                )
            _row(ws, f"Total {sec['section']}", sec["last"], sec["proposed"], bold=True)
        t = totals.get(kind, {})
        _row(ws, f"Total {heading.lower()}", t.get("last", 0), t.get("proposed", 0), bold=True)
        ws.append([])
    net = totals.get("net")
    if net:
        _row(ws, "Income less expenses", net["last"], net["proposed"], bold=True)
    for col, width in enumerate(WIDTHS, start=1):
        ws.column_dimensions[chr(64 + col)].width = width
    ws.freeze_panes = "A5"
    _notes(wb, data)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def _row(ws, name: str, last: int, proposed: int, why: str = "", check: str = "", *, bold=False):
    change = proposed - last
    ws.append([name, last, proposed, change, (change / last) if last else None, why, check])
    r = ws.max_row
    for col in (2, 3, 4):
        ws.cell(r, col).number_format = MONEY
    ws.cell(r, 5).number_format = PCT
    ws.cell(r, 6).alignment = Alignment(wrap_text=True, vertical="top")
    if bold:
        for cell in ws[r]:
            cell.font = _BOLD
    if check:
        for cell in ws[r]:
            cell.fill = _MARK


def _notes(wb: Workbook, data: dict) -> None:
    ws = wb.create_sheet("Notes")
    ws.column_dimensions["A"].width = 110
    ws.append(["What Hunter assumed"])
    ws["A1"].font = _BOLD
    for a in data.get("assumptions") or ["(nothing)"]:
        ws.append([a])
    ws.append([])
    ws.append(["What Hunter read"])
    ws.cell(ws.max_row, 1).font = _BOLD
    for s in data.get("sources") or []:
        ws.append([s])
    ws.append([])
    ws.append(
        [
            "Totals and changes are added up by the portal, not by Hunter. Rows marked in "
            "yellow are worth a second look."
        ]
    )
    for row in ws.iter_rows():
        row[0].alignment = Alignment(wrap_text=True, vertical="top")
