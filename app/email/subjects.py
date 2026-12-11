"""Subject lines: the community's prefix on every email to the management company.

A management company looks after several communities, so every email the portal sends
with management on it starts with the community's prefix ("Hunter's Run: ..."), whatever
feature sent it. The prefix is added once: a subject that already starts with it, after
any "Re:" or "Fwd:", is left as it is.
"""

from __future__ import annotations

import re

_REPLY = re.compile(r"^\s*((re|fwd?|aw|wg)\s*:\s*)+", re.IGNORECASE)


def with_prefix(subject: str, prefix: str, *, limit: int = 300) -> str:
    """`subject` with "prefix: " in front, unless it's already there, cut to `limit`."""
    prefix = " ".join(prefix.split()).rstrip(":").strip()
    subject = " ".join(subject.split())
    if not prefix:
        return subject[:limit]
    rest = _REPLY.sub("", subject)
    if rest.casefold().startswith(prefix.casefold()):
        return subject[:limit]
    return f"{prefix}: {subject}"[:limit]
