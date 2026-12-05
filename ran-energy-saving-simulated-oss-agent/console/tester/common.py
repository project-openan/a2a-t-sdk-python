"""Time helpers shared by the tester modules."""

from __future__ import annotations

from datetime import UTC, datetime

def _now_iso() -> str:
    """Return the current UTC time in ISO 8601 form."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


__all__ = [
    "_now_iso",
]
