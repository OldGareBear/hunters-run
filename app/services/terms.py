"""The Terms of Service and Privacy Policy, and the "I agree" step.

The text lives in app/templates/legal/: _terms.html, _privacy.html, and _user_terms.html
(the short terms everyone who signs in agrees to, shown on the agree page). TERMS_VERSION
names the version, like 2026-12-01. While it's empty, or while any of those files still
holds the placeholder, there are no terms pages and no one is asked to agree.

Once it's on, the person who signs an HOA up ticks a box for their HOA, everyone ticks one
when they accept an invite, and everyone else is asked once, at their next page after
signing in. Changing TERMS_VERSION asks everyone again. Each person's agreement is kept
on their account (users.terms_version and terms_accepted_at) and in the audit log.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from app.config import base_settings
from app.db import utcnow

log = logging.getLogger(__name__)

LEGAL_DIR = Path(__file__).resolve().parent.parent / "templates" / "legal"
PAGES = ("_terms.html", "_privacy.html", "_user_terms.html")
PLACEHOLDER = "data-placeholder"  # marks the stand-in text the repository ships with
# The version of the text in app/templates/legal/, used when TERMS_VERSION is empty. Change
# it whenever that text changes, so everyone is asked to agree again. TERMS_VERSION set to
# another name overrides it, and "off" turns the agree step off.
DEFAULT_VERSION = "2026-11-29"


@lru_cache
def _text_ready() -> bool:
    waiting = [n for n in PAGES if PLACEHOLDER in (LEGAL_DIR / n).read_text()]
    if waiting and base_settings().terms_version.strip().lower() != "off":
        log.warning("TERMS_VERSION is set but %s still hold placeholder text", ", ".join(waiting))
    return not waiting


def version() -> str:
    """The version everyone must agree to, or "" while the step is off."""
    v = base_settings().terms_version.strip()
    if v.lower() == "off":
        return ""
    return (v or DEFAULT_VERSION) if _text_ready() else ""


def on() -> bool:
    return bool(version())


def needed(user) -> bool:
    v = version()
    return bool(v) and (user.terms_version or "") != v


def record(target) -> None:
    """Note that a user (or a sign-up request) agreed to the current version, now."""
    target.terms_version = version()
    target.terms_accepted_at = utcnow()
