"""Addresses of this community's pages: as a browser on the site needs them, and in full,
for what another service is told (an OAuth issuer, an MCP server's address)."""

from __future__ import annotations

from starlette.requests import Request

from app.config import get_settings

# The path a community is served under on the platform's domain (app.main.PathMiddleware).
PREFIX_KEY = "hoa.prefix"


def path_for(request: Request, path: str) -> str:
    """The address of one of this community's pages, as its visitors' browser needs it."""
    return request.scope.get(PREFIX_KEY, "") + path


def public_url(request: Request, path: str = "") -> str:
    """The full address of one of this community's pages. The host is the one the
    community was found by, so it is one of the community's own."""
    scheme = "https" if get_settings().session_cookie_secure else request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}{path_for(request, path)}"
