"""Readable in light and dark, usable on a phone, and every page reachable by keyboard and
screen reader: contrast of the theme colours, the phone menu, the skip link, labelled fields."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from app.models import ChatMessage, Conversation
from app.permissions import Role

ROOT = Path(__file__).parents[1]
CSS = (ROOT / "app/static/app.css").read_text()
TEMPLATES = ROOT / "app/templates"


def _theme(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", block))


LIGHT = _theme(CSS.split("@media (prefers-color-scheme: dark)")[0].split("}", 1)[0])
DARK = {
    **LIGHT,
    **_theme(CSS.split("@media (prefers-color-scheme: dark)")[1].split("}\n}", 1)[0]),
}


def _luminance(hex_colour: str) -> float:
    def channel(c: int) -> float:
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_colour[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


# Text on the backgrounds it's drawn on: WCAG AA asks 4.5 to 1.
TEXT_PAIRS = [
    ("text", "bg"), ("text", "surface"), ("text", "pill"), ("text", "user-bubble"),
    ("text", "code-bg"),
    ("muted", "bg"), ("muted", "surface"), ("muted", "pill"), ("muted", "user-bubble"),
    ("accent", "bg"), ("accent", "surface"), ("accent", "pill"),
    ("accent-ink", "accent"), ("danger", "surface"), ("danger", "bg"), ("danger", "err-bg"),
    ("ok", "ok-bg"), ("ok", "surface"),
]  # fmt: skip
# Edges of fields and buttons, and the focus outline: 3 to 1.
EDGE_PAIRS = [("field", "bg"), ("field", "surface"), ("accent", "bg"), ("accent", "surface")]


@pytest.mark.parametrize("theme", [LIGHT, DARK], ids=["light", "dark"])
def test_text_and_edges_pass_contrast_in_both_themes(theme):
    low = [
        (f, b, round(contrast(theme[f], theme[b]), 2))
        for f, b in TEXT_PAIRS
        if contrast(theme[f], theme[b]) < 4.5
    ]
    low += [
        (f, b, round(contrast(theme[f], theme[b]), 2))
        for f, b in EDGE_PAIRS
        if contrast(theme[f], theme[b]) < 3
    ]
    assert low == []


@pytest.mark.parametrize("theme", [LIGHT, DARK], ids=["light", "dark"])
def test_each_slice_of_a_results_chart_stands_out_from_the_page(theme):
    """A poll's pie chart: every answer's colour is set apart from the card it sits on
    (3 to 1, as for any graphic), and each answer's is its own."""
    colours = [theme[f"chart-{i}"] for i in range(10)]
    assert len(set(colours)) == 10
    assert [c for c in colours if contrast(c, theme["surface"]) < 3] == []


def test_the_platform_pages_are_light_and_pass_contrast():
    """The sign-up and landing pages use the brand's own light colours (platform.css)."""
    css = (ROOT / "app/static/platform.css").read_text()
    root, rules = css.split(":root {", 1)[1].split("}", 1)
    theme = {**LIGHT, **_theme(root)}
    pairs = [*TEXT_PAIRS, ("text", "wash"), ("text", "sand"), ("muted", "wash"), ("muted", "sand")]
    pairs += [("clay", "bg"), ("clay", "surface"), ("accent", "wash")]
    low = [(f, b) for f, b in pairs if contrast(theme[f], theme[b]) < 4.5]
    low += [(f, b) for f, b in EDGE_PAIRS if contrast(theme[f], theme[b]) < 3]
    assert low == []
    assert "color-scheme: light;" in root
    assert re.findall(r"#[0-9a-fA-F]{3,6}\b", rules) == []


def test_colours_come_only_from_the_theme():
    """A colour written straight into a rule can't follow the theme, so it fails in one of them."""
    rules = CSS.split("@media (prefers-color-scheme: dark)")[1].split("}\n}", 1)[1]
    rules = CSS.split(":root {", 1)[0] + rules
    assert re.findall(r"#[0-9a-fA-F]{3,6}\b", rules) == []
    assert "opacity: .55" not in CSS.replace("button:disabled { opacity: .55", "")


def test_the_page_follows_the_phones_light_or_dark_setting():
    assert "@media (prefers-color-scheme: dark)" in CSS
    assert "color-scheme: light dark" in CSS


def test_text_scales_with_the_readers_font_size_and_motion_can_be_turned_down():
    assert "font: 1rem/1.55" in CSS
    assert "@media (prefers-reduced-motion: reduce)" in CSS
    assert ":focus-visible { outline: 3px solid var(--accent)" in CSS


def test_buttons_are_big_enough_to_tap():
    assert "min-height: 2.75rem" in CSS.split("button, .button {", 1)[1].split("}", 1)[0]


class Fields(HTMLParser):
    """Form fields with no label a screen reader would read out."""

    def __init__(self):
        super().__init__()
        self.in_label = 0
        self.label_for: set[str] = set()
        self.fields: list[tuple[str, dict, bool]] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "label":
            self.in_label += 1
            if a.get("for"):
                self.label_for.add(a["for"])
        elif tag in ("input", "textarea", "select") and a.get("type") not in (
            "hidden",
            "submit",
            "button",
        ):
            self.fields.append((tag, a, self.in_label > 0))

    def handle_endtag(self, tag):
        if tag == "label" and self.in_label:
            self.in_label -= 1

    def unlabelled(self) -> list[str]:
        return [
            f"{tag} {a.get('name')}"
            for tag, a, inside in self.fields
            if not (
                inside
                or a.get("aria-label")
                or a.get("aria-labelledby")
                or a.get("id") in self.label_for
            )
        ]


@pytest.mark.parametrize(
    "path",
    sorted(
        str(p.relative_to(TEMPLATES)) for p in TEMPLATES.rglob("*.html") if "emails" not in p.parts
    ),
)
def test_every_field_has_a_label_and_no_inline_styles(path):
    source = (TEMPLATES / path).read_text()
    parser = Fields()
    parser.feed(source)
    assert parser.unlabelled() == []
    assert not re.search(r"\sstyle=", source)  # the page's security policy blocks them


def test_the_menu_folds_behind_a_button_and_main_content_can_be_skipped_to(client_for):
    board = client_for(Role.BOARD)
    page = board.get("/documents").text
    assert page.index('class="skip" href="#main"') < page.index('class="topbar"')
    assert '<main id="main"' in page
    assert 'class="menu-toggle" aria-expanded="false" aria-controls="site-menu"' in page
    assert 'id="site-menu"' in page and '<nav aria-label="Main">' in page
    assert '<a href="/documents" aria-current="page">Documents</a>' in page
    assert '<a href="/calendar">Calendar</a>' in page
    # Without scripts the menu can't be opened, so a small stylesheet keeps it open.
    assert re.search(
        r'<noscript><link rel="stylesheet" href="/static/nojs.css\?v=\w+"></noscript>', page
    )


def test_signed_out_pages_have_no_menu_button(client):
    page = client.get("/login").text
    assert "menu-toggle" not in page and 'id="main"' in page


def test_hunters_answer_comes_before_the_earlier_questions(client_for, db):
    owner = client_for(Role.HOMEOWNER)
    conv = Conversation(user_id=owner.user.id, title="Pool hours")
    db.add(conv)
    db.flush()
    db.add_all(
        [
            ChatMessage(conversation_id=conv.id, role="user", content="When does the pool open?"),
            ChatMessage(
                conversation_id=conv.id, role="assistant", content="At 10 AM.", citations=[]
            ),
        ]
    )
    db.commit()

    page = owner.get(f"/chat/{conv.id}").text
    assert page.index('class="chat"') < page.index('class="chat-list"')
    assert '<h2 id="earlier-questions">Earlier questions</h2>' in page
    assert f'<a href="/chat/{conv.id}" aria-current="page">Pool hours</a>' in page
    assert '<label for="follow-up" class="visually-hidden">Ask Hunter a follow-up</label>' in page
    assert '<a class="button phone-only" href="/chat">New question</a>' in page

    start = owner.get("/chat").text
    assert '<label for="question" class="visually-hidden">Your question for Hunter</label>' in start


@pytest.mark.parametrize(
    "path",
    sorted(
        str(p.relative_to(TEMPLATES)) for p in TEMPLATES.rglob("*.html") if "emails" not in p.parts
    ),
)
def test_wide_tables_scroll_inside_their_box_on_a_phone(path):
    """Otherwise a table wider than the phone pushes the whole page sideways."""
    source = (TEMPLATES / path).read_text()
    for match in re.finditer(r"<table\b[^>]*>", source):
        if 'class="cal"' in match.group(0):
            continue  # the booking calendar has its own scroll box
        before = source[: match.start()].rstrip()
        assert before.endswith('<div class="table-scroll">'), match.group(0)
