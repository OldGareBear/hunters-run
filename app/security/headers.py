"""The Content-Security-Policy every page gets (app/main.py adds it)."""

from __future__ import annotations

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


def csp_sending_forms_to(origin: str) -> str:
    """The policy for a page whose form ends at another site: the consent page, whose
    Allow sends the browser back to the app. Browsers apply form-action to where a form's
    answer redirects too, so without the app's origin here they stop at the redirect and
    the page seems to hang. `origin` must be a checked scheme://host[:port]."""
    return CSP.replace("form-action 'self'", f"form-action 'self' {origin}")
