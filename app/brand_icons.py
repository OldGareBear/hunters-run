"""The small pictures an HOA can put beside its name in the portal's top bar.

The portal's own logo (the badge on the public site: two homes sharing a tree on the
common green) unless the HOA picks another, or plain shapes any community could pick: a
home, trees, a flower, the sun, hills, a mailbox. Nothing that reads as a faith's symbol
(no stars, crescents or crosses). The plain shapes are 24 by 24 line drawings in the
colour of the text around them, so the page's own colours (light or dark) decide how
they look; the logo keeps its own colours.

This module only knows the drawings; who may choose one is app/usecases/portal_look.py,
and the HOA's choice is its TOPBAR_ICON setting (app/config.py).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Icon:
    name: str
    label: str
    body: str  # the SVG's insides: a line drawing in currentColor, or the logo's own colours
    logo: bool = False  # drawn in its own colours on a 120 by 120 badge


# The public site's logo (app/static/platform/mark.svg), with the green ground drawn as
# its own shape so the drawing needs no ids and can sit on a page more than once.
_LOGO = (
    '<circle cx="60" cy="60" r="54" fill="#e9efe3"/>'
    '<path d="M10.7 82H109.3A54 54 0 0 1 10.7 82Z" fill="#2f6b4f"/>'
    '<circle cx="60" cy="60" r="54" fill="none" stroke="#2f6b4f" stroke-width="6"/>'
    '<path d="M60 82V60" stroke="#1f2a24" stroke-width="5" stroke-linecap="round"/>'
    '<circle cx="60" cy="47" r="16" fill="#2f6b4f"/>'
    '<path d="M22 82V67l11-10 11 10v15z" fill="#fffdf8" stroke="#1f2a24" stroke-width="4" '
    'stroke-linejoin="round"/>'
    '<path d="M18 69 33 55l15 14" fill="none" stroke="#c0703f" stroke-width="6" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
    '<path d="M76 82V67l11-10 11 10v15z" fill="#fffdf8" stroke="#1f2a24" stroke-width="4" '
    'stroke-linejoin="round"/>'
    '<path d="M72 69 87 55l15 14" fill="none" stroke="#c0703f" stroke-width="6" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
)


_SOFT = 'fill="currentColor" fill-opacity=".16"'
# Two rolling hills on a ground line, the near one on the left.
_HILLS = "M2.5 19.5c1.8-4 4.4-6.5 7.5-6.5 2.4 0 4.3 1.5 5.7 3.6 1-1 2.2-1.6 3.4-1.6.9 0 1.7.3 2.4.8"

ICONS: tuple[Icon, ...] = (
    Icon("logo", "The portal's logo", _LOGO, logo=True),
    Icon(
        "house",
        "A home",
        f'<path d="M5.5 10.2V20h13v-9.8L12 4.8Z" {_SOFT}/>'
        '<path d="M3 11.8 12 4.3l9 7.5"/><path d="M5.5 10.2V20h13v-9.8"/>'
        '<path d="M10 20v-5h4v5"/>',
    ),
    Icon(
        "tree",
        "A shade tree",
        f'<path d="M12 15.5c-4.1 0-7-2.5-7-5.9C5 6 8.1 3.5 12 3.5S19 6 19 9.6c0 3.4-2.9 5.9-7 '
        f'5.9Z" {_SOFT}/>'
        '<path d="M12 20.5v-8.5"/><path d="M12 14.5l2.6-2.4"/><path d="M8.5 20.5h7"/>',
    ),
    Icon(
        "leaf",
        "A leaf",
        f'<path d="M5 19C5 10.5 10.3 4.8 20 4c-.6 9.7-6.4 15-15 15Z" {_SOFT}/>'
        '<path d="M4 20 14 10"/>',
    ),
    Icon(
        "flower",
        "A flower",
        "".join(
            f'<circle cx="{x}" cy="{y}" r="2.1" {_SOFT}/>'
            for x, y in ((12, 5), (15.2, 7.3), (14, 11.2), (10, 11.2), (8.8, 7.3))
        )
        + '<circle cx="12" cy="8.4" r="1.2" fill="currentColor"/>'
        + '<path d="M12 13.6V21"/>'
        + '<path d="M12 18.6c1.5-1.6 3.2-2 4.6-1.7-.5 1.6-2.3 2.6-4.6 2.5"/>',
    ),
    Icon(
        "sun",
        "The sun",
        f'<circle cx="12" cy="12" r="4.2" {_SOFT}/>'
        '<path d="M12 2.8v2.4M12 18.8v2.4M2.8 12h2.4M18.8 12h2.4M5.5 5.5l1.7 1.7M16.8 16.8l1.7 '
        '1.7M5.5 18.5l1.7-1.7M16.8 7.2l1.7-1.7"/>',
    ),
    Icon(
        "hills",
        "Rolling hills",
        f'<path d="{_HILLS}V19.5Z" {_SOFT}/><path d="{_HILLS}"/><path d="M2.5 19.5h19"/>'
        '<circle cx="16.5" cy="6.5" r="2.3"/>',
    ),
    Icon(
        "mailbox",
        "A mailbox",
        f'<path d="M8.5 7.5H17a3 3 0 0 1 3 3v4.5H4.5v-3.5a4 4 0 0 1 4-4Z" {_SOFT}/>'
        '<path d="M8.5 7.5H17a3 3 0 0 1 3 3v4.5H4.5v-3.5a4 4 0 0 1 4-4Z"/>'
        '<path d="M8.5 7.5a4 4 0 0 1 4 4V15"/><path d="M15 15v6"/><path d="M15.5 10V4h3"/>',
    ),
)

BY_NAME: dict[str, Icon] = {icon.name: icon for icon in ICONS}
DEFAULT = "logo"
NONE = "none"  # the HOA's name on its own
CHOICES: tuple[str, ...] = (*BY_NAME, NONE)


def svg(name: str, *, size: int = 24) -> str:
    """The icon as an SVG element, hidden from screen readers (the name beside it is
    what they read), or "" for NONE or a name we don't know."""
    icon = BY_NAME.get(name)
    if icon is None:
        return ""
    if icon.logo:
        return (
            f'<svg class="brand-icon brand-logo" xmlns="http://www.w3.org/2000/svg" '
            f'viewBox="0 0 120 120" width="{size}" height="{size}" aria-hidden="true" '
            f'focusable="false">{icon.body}</svg>'
        )
    return (
        f'<svg class="brand-icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'width="{size}" height="{size}" fill="none" stroke="currentColor" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">'
        f"{icon.body}</svg>"
    )
