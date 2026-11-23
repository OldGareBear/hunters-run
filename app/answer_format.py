"""Hunter's answers as HTML: the small part of Markdown that models write in a chat.

Paragraphs, "- " and "1. " lists, a "#" heading line (shown bold), **bold**, *italic*
and `code`. The text is escaped first and nothing else becomes HTML, so links, images,
tables and raw HTML in an answer stay plain text. Markers left open, as at the end of an
answer that was cut short, are dropped rather than shown.
"""

from __future__ import annotations

import re

from markupsafe import Markup, escape

_BULLET = re.compile(r"^\s*[-*+•]\s+(.*)$")
_NUMBER = re.compile(r"^\s*(\d{1,3})[.)]\s+(.*)$")
_HEADING = re.compile(r"^\s*#{1,6}\s+(.*?)\s*#*\s*$")
_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")

_STRONG = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__")
_EM = re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])")
_CODE = re.compile(r"`([^`\n]+)`")
_STRAY = re.compile(r"\*\*|__|`")


def _inline(text: str) -> str:
    """Escaped text with the inline marks as tags. Escaping leaves * _ ` untouched."""
    out = str(escape(text))
    out = _CODE.sub(r"<code>\1</code>", out)
    out = _STRONG.sub(lambda m: f"<strong>{m.group(1) or m.group(2)}</strong>", out)
    out = _EM.sub(r"<em>\1</em>", out)
    return _STRAY.sub("", out)


def render(text: str) -> Markup:
    blocks: list[str] = []
    para: list[str] = []
    items: list[str] = []
    kind = ""  # "ul" or "ol" while a list is open
    start = 1

    def close_para() -> None:
        if para:
            blocks.append("<p>" + "<br>".join(_inline(line) for line in para) + "</p>")
            para.clear()

    def close_list() -> None:
        nonlocal kind
        if items:
            first = f' start="{start}"' if kind == "ol" and start != 1 else ""
            body = "".join(f"<li>{_inline(i)}</li>" for i in items)
            blocks.append(f"<{kind}{first}>{body}</{kind}>")
            items.clear()
        kind = ""

    for line in (text or "").replace("\r\n", "\n").split("\n"):
        if not line.strip():
            close_para()
            close_list()
            continue
        bullet, number = _BULLET.match(line), _NUMBER.match(line)
        if _RULE.match(line):
            close_para()
            close_list()
        elif bullet or number:
            close_para()
            want = "ul" if bullet else "ol"
            if kind != want:
                close_list()
                kind = want
                start = int(number.group(1)) if number else 1
            items.append(bullet.group(1) if bullet else number.group(2))
        elif heading := _HEADING.match(line):
            close_para()
            close_list()
            blocks.append(f"<p><strong>{_inline(heading.group(1))}</strong></p>")
        elif items:  # a wrapped line belongs to the item above it
            items[-1] += " " + line.strip()
        else:
            para.append(line.strip())
    close_para()
    close_list()
    return Markup("".join(blocks))  # noqa: S704 - every piece was escaped in _inline
