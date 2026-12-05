"""Coercion and bounds checks of tester batch parameters."""

from __future__ import annotations

from data_model.run_constants import LANGUAGE_ZH, PROTOCOL_PURE, SUPPORTED_LANGUAGES

from console.tester.corpus.catalog import PROTOCOL_A2A
from console.tester.constants import (
    DEFAULT_CONCURRENCY,
    DEFAULT_ROUNDS,
    MAX_CONCURRENCY,
    MAX_ROUNDS,
)
from console.tester.messages import TesterMessages

def validate_concurrency(
    value: object, messages: TesterMessages | None = None
) -> int:
    """Return the requested item concurrency, rejecting values outside ``1..MAX_CONCURRENCY``."""
    if messages is None:
        messages = TesterMessages()
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(messages.get("concurrency_must_be_int"))
    if value < 1 or value > MAX_CONCURRENCY:
        raise ValueError(
            messages.get("concurrency_out_of_range", min=1, max=MAX_CONCURRENCY)
        )
    return value


def _clamp_concurrency(value: object) -> int:
    """Return a persisted concurrency, normalized to the supported range (old docs get 1)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_CONCURRENCY
    return min(MAX_CONCURRENCY, max(DEFAULT_CONCURRENCY, value))


def validate_rounds(value: object, messages: TesterMessages | None = None) -> int:
    """Return the requested batch rounds, rejecting values outside ``1..MAX_ROUNDS``."""
    if messages is None:
        messages = TesterMessages()
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(messages.get("rounds_must_be_int"))
    if value < DEFAULT_ROUNDS or value > MAX_ROUNDS:
        raise ValueError(
            messages.get("rounds_out_of_range", min=DEFAULT_ROUNDS, max=MAX_ROUNDS)
        )
    return value


def _clamp_rounds(value: object) -> int:
    """Return a persisted round value, normalized to the supported range (old docs get 1)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_ROUNDS
    return min(MAX_ROUNDS, max(DEFAULT_ROUNDS, value))


def _positive_or_none(value: float | None) -> float | None:
    """Return a positive float, or ``None`` when the caller wants the per-case value."""
    if value is None:
        return None
    return max(1.0, float(value))


def _optional_float(value: object) -> float | None:
    """Return a float persisted in a batch document, or ``None`` when absent/invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _optional_text(value: object) -> str:
    """Return a text field persisted in a batch document, or an empty string."""
    return value if isinstance(value, str) else ""


def _language_or_default(value: object) -> str:
    """Return a supported batch language, defaulting to Chinese (history was Chinese-only)."""
    if isinstance(value, str) and value in SUPPORTED_LANGUAGES:
        return value
    return LANGUAGE_ZH


def _runtime_protocol(protocol: str) -> str:
    """Map the catalog protocol label to the value the run manager expects."""
    return PROTOCOL_PURE if protocol == PROTOCOL_A2A else protocol


__all__ = [
    "_clamp_concurrency",
    "_clamp_rounds",
    "_language_or_default",
    "_optional_float",
    "_optional_text",
    "_positive_or_none",
    "_runtime_protocol",
    "validate_concurrency",
    "validate_rounds",
]
