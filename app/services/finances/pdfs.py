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


@dataclass
class Prepared:
    """What the model reads: the report without its owner pages, and their totals."""

    pdf: bytes
    pages: int
    dropped: list[int] = field(default_factory=list)  # 1-based page numbers cut out
    totals: list[str] = field(default_factory=list)
    text: str = ""  # the text of the pages kept, for checking figures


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


def prepare(data: bytes) -> Prepared:
    from pypdf import PdfReader, PdfWriter

    texts = page_texts(data)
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
    dropped.sort()
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter()
    for i, page in enumerate(reader.pages):
        if i + 1 not in dropped:
            writer.add_page(page)
    buf = io.BytesIO()
    writer.write(buf)
    kept_text = "\n".join(t for i, t in enumerate(texts) if i + 1 not in dropped)
    return Prepared(
        pdf=buf.getvalue(),
        pages=len(texts),
        dropped=dropped,
        totals=owner_totals(texts, dropped),
        text=kept_text,
    )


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
