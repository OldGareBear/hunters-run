"""Light or dark pages: each person picks one for their own account, or follows their
device's setting. The colours for each live in app/static/app.css."""

from __future__ import annotations

DEVICE = "device"
LIGHT = "light"
DARK = "dark"

# In the order a person sees them, with the words they see.
CHOICES: dict[str, str] = {LIGHT: "Light", DARK: "Dark", DEVICE: "Same as this device"}


def theme(choice: str | None) -> str | None:
    """What the page's <html data-theme> says: "light" or "dark", or nothing to follow the
    device (also for a value this portal doesn't know)."""
    return choice if choice in (LIGHT, DARK) else None
