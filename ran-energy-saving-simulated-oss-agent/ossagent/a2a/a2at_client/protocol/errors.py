"""Errors of the A2A negotiation domain."""

from __future__ import annotations


class ClientFlowError(RuntimeError):
    """Raised when the server sends content the client flow cannot handle."""


__all__ = ["ClientFlowError"]
