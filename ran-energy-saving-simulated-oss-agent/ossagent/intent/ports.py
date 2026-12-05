"""The intent-understanding port.

A deployment may replace the ADK reading with its own business system; the run only needs the
protocol below.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from ossagent.intent.domain import OperatorRequest, ProcessedIntent


@runtime_checkable
class IntentProcessor(Protocol):
    """One business-system intent understanding step."""

    async def process(self, request: OperatorRequest) -> ProcessedIntent:
        """Return the normalized intent of one operator request."""
        ...


__all__ = ["IntentProcessor"]
