"""Dogstorm: a dog-gods conquest game, an Easter egg at the platform's own address.

https://WEB_DOMAIN/dogstorm serves one self-contained page. It is public on purpose and
touches nothing else: no sign-in, no session or CSRF cookie, no database, no community.
The page keeps its saved game in the visitor's own browser.
"""

from __future__ import annotations

import base64
import hashlib
import re
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

PAGE = Path(__file__).resolve().parent.parent / "games" / "dogstorm.html"
PATHS = ("/dogstorm", "/dogstorm/")

router = APIRouter()

_SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)


@lru_cache(maxsize=1)
def page() -> tuple[str, str]:
    """The page, and the content security policy that lets only its own script run.

    The game is one file with its script inline, so the policy names that script by its
    hash instead of allowing inline scripts in general. Its styles are inline too, and
    its fonts come from Google Fonts."""
    html = PAGE.read_text(encoding="utf-8")
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"
        for s in _SCRIPT.findall(html)
    )
    csp = (
        "default-src 'none'; "
        f"script-src {hashes}; "
        "style-src 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return html, csp


def dogstorm() -> HTMLResponse:
    html, csp = page()
    return HTMLResponse(
        html,
        headers={"Content-Security-Policy": csp, "Cache-Control": "public, max-age=300"},
    )


for _path in PATHS:
    router.add_api_route(_path, dogstorm, methods=["GET"], include_in_schema=False)
