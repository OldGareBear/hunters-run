"""Reading a management report PDF without the model: is it a monthly financial report,
and the copy the model reads, with the pages that list owners one by one cut out.

Plain functions over bytes, with no database."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

# Pages that list owners or units one by one (receivables by owner, ledgers, collections).
# They're cut from what the model reads; only their totals lines are kept.
OWNER_PAGE = re.compile(
    r"detail\s+by\s+(owner|unit|resident|tenant)|collections\s+and\s+charges"
    r"|(owner|resident|tenant|unit)\s+ledger|delinquen\w*\s+(detail|report|list)"
    r"|legal\s+history|aged\s+(receivables|delinquen)\w*\s+(detail|report\s+detail)",
    re.I,
)
# What a monthly financial report holds; three of these and it's one.
SIGNS = (
    re.compile(
        r"budget\s+(comparison|vs\.?|variance)|receipts\s+and\s+disbursements"
        r"|income\s+statement|actual\s+vs\.?\s+budget",
        re.I,
    ),
    re.compile(r"bank\s+reconciliation|reconciled\s+(bank\s+)?balance", re.I),
    re.compile(r"cash\s+balance|balance\s+sheet|cash\s+summary", re.I),
    re.compile(r"check\s+register|disbursements?\s+(register|report)|general\s+ledger", re.I),
    re.compile(r"aged\s+receivables|receivables?\s+aging|delinquen", re.I),
    re.compile(r"journal\s+(register|entries)|deposit\s+(summary|register)", re.I),
)
_TOTAL = re.compile(r"^\s*(grand\s+)?total\b", re.I)
_BUCKETS = re.compile(r"(0\s*-\s*30|31\s*-\s*60|over\s*90)", re.I)
_WORD = re.compile(r"[A-Za-z][A-Za-z'&.]*")
_SHORT_NUMBER = re.compile(r"(?<![\d,.$])\b\d{1,5}\b(?![\d,.])")
_MONEY = re.compile(r"-?\$?\(?-?\d{1,3}(?:,\d{3})*\.\d{2}\)?")
KEEP_WORDS = {"grand", "total", "totals"}


class NotAPdf(ValueError):
    pass


# The pieces a report is read in, each by its own request: what each holds, in words.
SECTIONS: dict[str, str] = {
    "summary": "cash balances and income and spending against budget",
    "activity": "money in and out: deposits, checks and payments, journal entries",
    "owed": "what's owed: unpaid bills and the receivables totals",
    "bank": "bank statements and bank reconciliations",
}
# Which section a page starts, by the words at its top; tried in this order. A page with
# none continues the section before it (a table can run over several pages).
_STARTS = (
    (
        "bank",
        re.compile(
            r"bank\s+reconciliation|reconciliation\s+(report|summary)|reconciled\s+bank"
            r"|statement\s+(period|date|ending)|daily\s+(ending\s+)?balance",
            re.I,
        ),
    ),
    (
        "owed",
        re.compile(
            r"payables?\s+(aging|report|detail)|accounts\s+payable|vendor\s+code"
            r"|unpaid\s+(bills|invoices)|open\s+invoices",
            re.I,
        ),
    ),
    (
        "activity",
        re.compile(
            r"check\s+register|disbursements?|general\s+ledger|journal\s+(register|entries)"
            r"|deposit\s+(summary|register|detail)|cash\s+receipts|transaction\s+(register|detail)",
            re.I,
        ),
    ),
    (
        "summary",
        re.compile(
            r"budget|income\s+statement|balance\s+sheet|cash\s+balance|cash\s+summary"
            r"|operating\s+statement|profit\s+and\s+loss|\bPTD\b|\bYTD\b",
            re.I,
        ),
    ),
)
SCANNED_CHARS = 40  # a page with less text than this is a scanned image


@dataclass
class Section:
    key: str  # one of SECTIONS
    pages: list[int]  # 1-based page numbers in the original report
    pdf: bytes
    text: str


@dataclass
class Prepared:
    """What the model reads: the report without its owner pages, and their totals, as
    one file and in section-sized pieces."""

    pdf: bytes
    pages: int
    dropped: list[int] = field(default_factory=list)  # 1-based page numbers cut out
    totals: list[str] = field(default_factory=list)
    text: str = ""  # the text of the pages kept, for checking figures
    sections: list[Section] = field(default_factory=list)
    units: list[dict] = field(default_factory=list)  # unit_rows: each unit's balance, no name


def _scanned(text: str, has_image: bool) -> bool:
    """A picture of a page: an image and next to no text of its own."""
    bare = re.sub(r"page\s+\d+\s+of\s+\d+", "", text, flags=re.I).strip()
    return has_image and len(bare) < SCANNED_CHARS


def section_of(text: str, before: str | None, has_image: bool = False) -> str:
    """The section a page belongs to: a scanned page is a bank page (statements, check
    images and reconciliations are what managers scan), a page whose top names a section
    starts it, and any other page continues the one before it."""
    if _scanned(text, has_image):
        return "bank"
    head = text[:400]
    for key, sign in _STARTS:
        if sign.search(head):
            return key
    return before or "summary"


def page_texts(data: bytes) -> list[str]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise NotAPdf("it's password-protected")
        return [(p.extract_text() or "") for p in reader.pages]
    except NotAPdf:
        raise
    except Exception as exc:  # pypdf raises many kinds on a broken file
        raise NotAPdf(f"it couldn't be read ({type(exc).__name__})") from exc


def looks_like_report(texts: list[str]) -> bool:
    """A monthly financial report: at least three of its usual sections show."""
    words = "\n".join(texts[:60])
    return sum(bool(sign.search(words)) for sign in SIGNS) >= 3


_OWNER_COLUMNS = re.compile(
    r"\b(unit|owner\s*code|owner|resident|tenant)\b[^\n]{0,80}\bname\b"
    r"|\bname\b[^\n]{0,80}\b(unit|owner|resident|tenant)\b",
    re.I,
)


def is_owner_page(text: str) -> bool:
    """A page that lists owners or units one by one: its title says so anywhere on it, or
    its first lines are column headings for a unit or owner and a name."""
    return bool(OWNER_PAGE.search(text) or _OWNER_COLUMNS.search(text[:300]))


def _clean_total(line: str) -> str:
    """A totals line with every word but 'total' and every short number (a unit, a code)
    taken out, so no name or unit survives."""
    line = _WORD.sub(lambda m: m.group(0) if m.group(0).lower() in KEEP_WORDS else "", line)
    line = _SHORT_NUMBER.sub("", line)
    return " ".join(line.replace(" - ", " ").split())


_HEADING_WORDS = {
    "total",
    "unpaid",
    "charges",
    "days",
    "over",
    "less",
    "prepayments",
    "prepaid",
    "prepay",
    "balance",
    "current",
    "due",
    "amount",
    "owed",
    "credits",
    "net",
}


def _heading(lines: list[str]) -> str:
    """The aging columns' headings from the top of a cut page, words like 'over 90 days'
    only, so the totals line can be read."""
    out = []
    for line in lines[:30]:
        words = line.lower().replace("-", " ").split()
        if words and all(w in _HEADING_WORDS or w.isdigit() and len(w) <= 3 for w in words):
            out.append(" ".join(line.split()))
    joined = " ".join(out)
    return joined if _BUCKETS.search(joined) else ""


def owner_totals(texts: list[str], dropped: list[int]) -> list[str]:
    """From each run of cut pages, its column headings and its last totals lines (a grand
    total where there is one), cleaned."""
    out: list[str] = []
    runs: list[list[int]] = []
    for n in dropped:
        if runs and runs[-1][-1] == n - 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    for run in runs:
        lines = [ln for n in run for ln in texts[n - 1].splitlines()]
        header = _heading(texts[run[0] - 1].splitlines())
        grand = [ln for ln in lines if re.match(r"^\s*grand\s+total\b", ln, re.I)]
        totals = grand or [ln for ln in lines if _TOTAL.match(ln) and _MONEY.search(ln)][-1:]
        kept = [c for c in (_clean_total(t) for t in totals) if _MONEY.search(c)]
        if kept:
            first = texts[run[0] - 1].strip().splitlines()
            title = next((" ".join(t.split()) for t in first if OWNER_PAGE.search(t)), "")
            out.append(
                "\n".join(x for x in (title and f"[{_clean_total(title) or title}]", header) if x)
                + ("\n" if header or title else "")
                + "\n".join(kept)
            )
    return out


def owner_pages(texts: list[str]) -> list[int]:
    """The 1-based numbers of the pages that list owners one by one, with any page that
    carries one on without a heading of its own."""
    dropped = [i + 1 for i, t in enumerate(texts) if is_owner_page(t)]
    # A page that follows an owner page with no heading of its own continues it.
    for i, t in enumerate(texts):
        n = i + 1
        if (
            n - 1 in dropped
            and n not in dropped
            and t.strip()
            and not any(sign.search(t[:300]) for sign in SIGNS)
            and re.search(r"\b(unit|owner|resident)\b", t[:400], re.I)
        ):
            dropped.append(n)
    return sorted(dropped)


def prepare(data: bytes) -> Prepared:
    from pypdf import PdfReader

    texts = page_texts(data)
    dropped = owner_pages(texts)
    reader = PdfReader(io.BytesIO(data))
    kept = [i for i in range(len(texts)) if i + 1 not in dropped]
    groups: dict[str, list[int]] = {}
    before: str | None = None
    for i in kept:
        before = section_of(texts[i], before, _has_image(reader.pages[i]))
        groups.setdefault(before, []).append(i)
    sections = [
        Section(
            key, [i + 1 for i in idx], _pages_pdf(reader, idx), "\n".join(texts[i] for i in idx)
        )
        for key in SECTIONS
        if (idx := groups.get(key))
    ]
    return Prepared(
        pdf=_pages_pdf(reader, kept),
        pages=len(texts),
        dropped=dropped,
        totals=owner_totals(texts, dropped),
        text="\n".join(texts[i] for i in kept),
        sections=sections,
        units=unit_rows(texts, dropped),
    )


# --- Each unit's balance from the owner pages, with no name -----------------------------
#
# The receivables aging lists units one by one. Code (never the model) keeps, for each
# unit, its number and the aging columns, and drops everything else on the row: the
# owner's name, their account code, a status. A row starts at a line that begins with a
# unit number ("503" or "001-0503"); its figures are the money amounts that follow, up to
# the next unit. Where a unit has a line per charge, its own "Total" line is used.
UNIT_FIELDS = ("unpaid", "days_0_30", "days_31_60", "days_61_90", "over_90", "prepaid", "balance")
_UNIT_START = re.compile(r"^\s*(\d{1,4}(?:-\d{1,5})?)(?=\s|$)")
_PAGE_TOTAL = re.compile(r"^\s*(grand\s+)?total\s+\S", re.I)
_OWN_TOTAL = re.compile(r"^\s*total\s*$", re.I)
_RANGE = re.compile(r"^\s*\d+\s+-\s")  # "0 - 30 days", "149 - Hunters Run": not a unit
# An aging page names its columns ("31 - 60", "Over 90"). Other owner pages, such as a
# collections ledger, list units with other figures that must not be read as aging.
_AGING_COLUMNS = re.compile(r"\b31\s*-\s*60\b|\bover\s+90\b", re.I)
UNITS_VERSION = 2  # bump when unit_rows reads a file differently, so held reports are read again


def _amount(text: str) -> float:
    neg = text.startswith("-") or "(" in text or "-" in text[:2]
    value = float(re.sub(r"[^\d.]", "", text))
    return -value if neg else value


def _unit_figures(lines: list[str]) -> list[float] | None:
    own = [i for i, ln in enumerate(lines) if _OWN_TOTAL.match(ln)]
    after = "\n".join(lines[own[-1] + 1 :] if own else lines[1:])
    found = [_amount(m) for m in _MONEY.findall(after)]
    return found[: len(UNIT_FIELDS)] if len(found) >= len(UNIT_FIELDS) else None


def _unit_id(raw: str, prefix: str) -> str:
    if prefix and raw.startswith(prefix):
        raw = raw[len(prefix) :]
    return raw.lstrip("0") or "0"


def unit_rows(texts: list[str], dropped: list[int]) -> list[dict]:
    """Each unit on the cut owner pages, as {"unit", and the UNIT_FIELDS}: its number and
    its aging, never its owner's name. Empty when the pages can't be read this way."""
    aging = [n for n in dropped if _AGING_COLUMNS.search(texts[n - 1])] or dropped
    lines = [ln for n in aging for ln in texts[n - 1].splitlines()]
    blocks: list[tuple[str, list[str]]] = []
    for ln in lines:
        if _PAGE_TOTAL.match(ln):
            blocks.append(("", []))  # a totals line ends the unit before it
            continue
        m = None if _RANGE.match(ln) else _UNIT_START.match(ln)
        if m:
            blocks.append((m.group(1), [ln]))
        elif blocks:
            blocks[-1][1].append(ln)
    rows = []
    for raw, block in blocks:
        figures = _unit_figures(block) if raw else None
        if figures is not None:
            rows.append((raw, figures))
    if not rows:
        return []
    heads = {r.split("-")[0] + "-" for r, _ in rows if "-" in r}
    prefix = heads.pop() if len(heads) == 1 and all("-" in r for r, _ in rows) else ""
    out: dict[str, dict] = {}
    for raw, figures in rows:
        unit = _unit_id(raw, prefix)
        # A unit read twice keeps its first reading, which is the aging's own.
        out.setdefault(unit, {"unit": unit, **dict(zip(UNIT_FIELDS, figures, strict=True))})
    return list(out.values())


def _has_image(page) -> bool:
    try:
        return bool(page.images)
    except Exception:  # an odd image pypdf can't decode is still an image
        return True


def _pages_pdf(reader, indexes: list[int]) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for i in indexes:
        writer.add_page(reader.pages[i])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def cents_in(text: str) -> set[int]:
    """Every money amount written in the text, in cents, as a positive number."""
    out = set()
    for m in _MONEY.finditer(text):
        raw = m.group(0).replace("$", "").replace(",", "").replace("(", "").replace(")", "")
        try:
            out.add(abs(round(float(raw) * 100)))
        except ValueError:
            continue
    return out
