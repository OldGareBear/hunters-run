"""Use-case views as JSON: dataclasses become objects, tuples lists, and dates, times
and datetimes ISO 8601 strings."""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, time
from typing import Any


def plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    return value
