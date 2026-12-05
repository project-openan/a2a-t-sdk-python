"""Small text helpers shared by the negotiation readers."""

from __future__ import annotations

from collections.abc import Mapping


def string_field(event: Mapping[str, object], key: str) -> str | None:
    """Return one string field of a normalized event, ``None`` when absent or not a string."""
    value = event.get(key)
    return value if isinstance(value, str) and value else None


__all__ = ["string_field"]
