"""Spreadsheets (.xlsx, .xls, .csv) as text Hunter can search and cite.

Plain cell text loses which number belongs to which column, so each row is written
with its column names: "Assessments (4100-0000) | Jan 2030: 1,000.50; Budget 2031: 12,500".
Every passage starts with the sheet's name, its title lines and its columns, so a
passage found on its own still says what it is.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time

MAX_BYTES = 10_000_000
MAX_UNZIPPED_BYTES = 60_000_000
MAX_ROWS = 5_000  # per sheet
MAX_COLS = 60
MAX_CHARS = 400_000  # per file, so one huge export can't swamp the index
PAGE_CHARS = 1_500
MAX_CONTEXT_LINES = 3

NUMBER, TEXT, DATE = "number", "text", "date"
_CODE = re.compile(r"^[\d][\d\-./]*$")
_NUMERIC = re.compile(r"^\(?-?[$€£]?\s*-?[\d,]*\.?\d+\s*%?\)?$")


class SheetError(Exception):
    pass


@dataclass
class Cell:
    text: str
    kind: str


Grid = list[list[Cell | None]]


def sheet_pages(data: bytes, kind: str) -> list[tuple[str, Grid]]:
    """(sheet name, grid) for each sheet in the file. `kind` is xlsx, xls or csv."""
    if len(data) > MAX_BYTES:
        raise SheetError(f"The spreadsheet is over {MAX_BYTES // 1_000_000} MB.")
    if kind == "xlsx":
        return _xlsx(data)
    if kind == "xls":
        return _xls(data)
    return [("Sheet", _csv(data))]


# Cell text -----------------------------------------------------------------


def _number(v: float | int, fmt: str = "") -> str:
    if "%" in fmt:
        s = f"{v * 100:.2f}".rstrip("0").rstrip(".")
        return f"{s}%"
    if isinstance(v, int) or float(v).is_integer():
        return f"{int(v):,}"
    if abs(v) >= 1:
        return f"{v:,.2f}"
    return f"{v:.4g}"


def _date(v: datetime | date | time, fmt: str = "") -> str:
    if isinstance(v, time):
        return v.strftime("%H:%M")
    if isinstance(v, datetime) and (v.hour or v.minute):
        return v.strftime("%Y-%m-%d %H:%M")
    day = v.date() if isinstance(v, datetime) else v
    f = fmt.lower()
    if f and "d" not in f and "m" in f and "y" in f:  # a month heading like Jan-23
        return day.strftime("%b %Y")
    return day.isoformat()


def _text(v: str) -> Cell | None:
    t = " ".join(str(v).split())
    if not t:
        return None
    return Cell(t, NUMBER if _NUMERIC.match(t) and any(c.isdigit() for c in t) else TEXT)


def _value(v, fmt: str = "") -> Cell | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return Cell("yes" if v else "no", TEXT)
    if isinstance(v, (int, float)):
        return Cell(_number(v, fmt), NUMBER)
    if isinstance(v, (datetime, date, time)):
        return Cell(_date(v, fmt), DATE)
    cell = _text(str(v))
    # Text that only looks like a number ("2030", "4100-0000") stays a label here;
    # only a real number cell counts as a value in an Excel file.
    return Cell(cell.text, TEXT) if cell else None


# Readers -------------------------------------------------------------------


def _xlsx(data: bytes) -> list[tuple[str, Grid]]:
    from openpyxl import load_workbook

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED_BYTES:
                raise SheetError("The spreadsheet is too big to read.")
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except SheetError:
        raise
    except Exception as exc:  # openpyxl raises many kinds of errors on a bad file
        raise SheetError("Couldn't read the Excel spreadsheet.") from exc
    out = []
    try:
        for sheet in book.worksheets:
            grid: Grid = []
            for row in sheet.iter_rows(max_col=MAX_COLS):
                if len(grid) >= MAX_ROWS:
                    break
                grid.append([_value(c.value, getattr(c, "number_format", "") or "") for c in row])
            out.append((sheet.title, grid))
    except Exception as exc:
        raise SheetError("Couldn't read the Excel spreadsheet.") from exc
    finally:
        book.close()
    return out


def _xls(data: bytes) -> list[tuple[str, Grid]]:
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=data, on_demand=True)
    except Exception as exc:
        raise SheetError("Couldn't read the Excel 97-2003 spreadsheet (.xls).") from exc
    out = []
    try:
        for i in range(book.nsheets):
            sheet = book.sheet_by_index(i)
            grid: Grid = []
            for r in range(min(sheet.nrows, MAX_ROWS)):
                row: list[Cell | None] = []
                for c in range(min(sheet.ncols, MAX_COLS)):
                    cell = sheet.cell(r, c)
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            row.append(_value(xlrd.xldate_as_datetime(cell.value, book.datemode)))
                        except Exception:
                            row.append(_value(cell.value))
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        row.append(_value(bool(cell.value)))
                    elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
                        row.append(None)
                    else:
                        row.append(_value(cell.value))
                grid.append(row)
            out.append((sheet.name, grid))
            book.unload_sheet(i)
    except Exception as exc:
        raise SheetError("Couldn't read the Excel 97-2003 spreadsheet (.xls).") from exc
    finally:
        book.release_resources()
    return out


def decode_csv(data: bytes) -> str:
    if b"\x00" in data[:4096]:
        raise SheetError("The .csv file isn't text.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")  # Excel's own CSV on Windows


def _csv(data: bytes) -> Grid:
    text = decode_csv(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    grid: Grid = []
    for row in csv.reader(io.StringIO(text), dialect):
        if len(grid) >= MAX_ROWS:
            break
        grid.append([_text(v) for v in row[:MAX_COLS]])
    return grid


# Layout --------------------------------------------------------------------


def _cells(row: list[Cell | None]) -> dict[int, Cell]:
    return {i: c for i, c in enumerate(row) if c is not None}


def _header_at(rows: list[dict[int, Cell]], i: int) -> dict[int, str] | None:
    """Row i as column names, if it is one: labels with numbers under them, or, on a
    sheet with no numbers, three or more labels with values under them."""
    cells = rows[i]
    labels = {c: v.text for c, v in cells.items() if v.kind in (TEXT, DATE)}
    if len(labels) < 2 or any(v.kind == NUMBER for v in cells.values()):
        return None
    below = [r for r in rows[i + 1 : i + 6] if r]
    if not below:
        return None
    numbered = [c for r in below for c, v in r.items() if v.kind == NUMBER]
    if numbered:
        return labels if len(set(numbered) & set(labels)) >= 1 else None
    if len(labels) >= 3 and len(set(below[0]) & set(labels)) >= 2:
        return labels
    return None


def _line(cells: dict[int, Cell], header: dict[int, str] | None) -> str:
    if not header:
        return " | ".join(v.text for _, v in sorted(cells.items()))
    names = [v.text for c, v in sorted(cells.items()) if c not in header]
    values = [f"{header[c]}: {v.text}" for c, v in sorted(cells.items()) if c in header]
    if len(names) == 2 and _CODE.match(names[0]):
        name = f"{names[1]} ({names[0]})"
    else:
        name = " ".join(names)
    if name and values:
        return f"{name} | " + "; ".join(values)
    return name or "; ".join(values)


def layout(name: str, grid: Grid) -> list[str]:
    """One sheet as passages of about PAGE_CHARS, each starting with the sheet's name,
    its title lines and its columns."""
    rows = [_cells(r) for r in grid]
    context: list[str] = []
    header: dict[int, str] | None = None
    pages: list[str] = []
    lines: list[str] = []
    has_text_header = False

    def prefix() -> str:
        head = [f"Sheet: {name}", *context[:MAX_CONTEXT_LINES]]
        if header:
            head.append("Columns: " + ", ".join(header[c] for c in sorted(header)))
        return "\n".join(head)

    def flush() -> None:
        nonlocal lines
        if lines:
            pages.append(prefix() + "\n" + "\n".join(lines))
        lines = []

    for i, cells in enumerate(rows):
        if not cells:
            continue
        found = _header_at(rows, i)
        # A text-only header counts once per sheet; a header with numbers under it
        # can start a new table further down.
        numeric = found is not None and any(
            v.kind == NUMBER for r in rows[i + 1 : i + 6] for v in r.values()
        )
        if found and (numeric or not has_text_header):
            flush()
            header, has_text_header = found, has_text_header or not numeric
            continue
        line = _line(cells, header)
        if header is None and not pages and not lines and len(context) < MAX_CONTEXT_LINES:
            context.append(line)  # title lines above the first table
            continue
        size = len(prefix()) + sum(len(x) + 1 for x in lines) + len(line)
        if lines and size > PAGE_CHARS:
            flush()
        lines.append(line)
    flush()
    if not pages and context:  # a sheet of a few lines only
        pages.append("\n".join([f"Sheet: {name}", *context]))
    return pages


def sheet_texts(data: bytes, kind: str) -> list[str]:
    """Every sheet's passages, in order, up to MAX_CHARS in all."""
    out: list[str] = []
    total = 0
    for name, grid in sheet_pages(data, kind):
        for page in layout(name, grid):
            if total + len(page) > MAX_CHARS:
                return out
            out.append(page)
            total += len(page)
    return out
