"""Ports of the negotiation decision subsystem.

The application asks for one decision per inbound proposal and never cares who produces it: an
ADK model, a scripted double or an operator. The timeout is an application-level event, not a
protocol decision, so it is part of this contract too.
"""

from __future__ import annotations

from typing import Final, Protocol, runtime_checkable

from a2a_t.core.metadata import NegotiationContext

from data_model.models import NegotiationDecision, NegotiationProposeView

#: Default budget of one manual decision (design §12: five minutes).
DEFAULT_MANUAL_TIMEOUT_SECONDS: Final[float] = 300.0


class DecisionTimeoutError(Exception):
    """The local wait window expired without an operator decision.

    This is not a protocol decision. A provider that keeps waiting uses this exception only to
    notify the UI that another window expired; the flow must never turn it into a message. If it
    escapes to the flow, the wait sink was never installed, which is a wiring error: fail the run
    loudly instead of sending an abort the operator never chose.
    """

    def __init__(
        self,
        *,
        round_number: int,
        window_seconds: float,
        expired_windows: int,
    ) -> None:
        """Describe one expired local window."""
        self.round_number = round_number
        self.window_seconds = window_seconds
        self.expired_windows = expired_windows
        super().__init__(
            f"no operator decision within {window_seconds:g}s (round {round_number}); "
            f"window {expired_windows} expired"
        )


class DecisionProviderError(RuntimeError):
    """Raised when a provider cannot produce a decision."""


@runtime_checkable
class NegotiationDecisionProvider(Protocol):
    """Decide how the client answers one inbound negotiation proposal.

    Implementations may call an LLM, read a script, or wait for a human. They must return a
    :class:`NegotiationDecision` and must not send protocol messages or change the round.
    """

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision: ...


__all__ = [
    "DEFAULT_MANUAL_TIMEOUT_SECONDS",
    "DecisionProviderError",
    "DecisionTimeoutError",
    "NegotiationDecisionProvider",
]
