"""Operator-confirmation decision providers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from a2a_t.core.metadata import NegotiationContext
from data_model.models import DecisionBasis, NegotiationDecision, NegotiationProposeView

from ossagent.negotiation.adapters.adk import AdkDecisionProvider
from ossagent.negotiation.ports import (
    DEFAULT_MANUAL_TIMEOUT_SECONDS,
    DecisionTimeoutError,
    NegotiationDecisionProvider,
)

_LOGGER = logging.getLogger("ran_energy_saving.decision_provider")

class ConfirmingDecisionProvider:
    """Wrap a decision provider with a human confirmation step.

    The inner provider (the ADK decision agent) produces the recommendation. The flow waits for it
    before opening the page's confirmation card, so the engineer always sees the analysis and the
    concrete answer together. The recommendation is published through the sink; the decision that
    finally leaves the client is always the submitted one.

    There is no separate recommendation budget: the model call is bounded by the configured LLM
    transport timeout. A failed or timed-out recommendation is published as ``None`` and the page
    still opens the manual card, so an agent failure never takes the decision away.

    Attributes:
        timeout_seconds: Human wait budget, forwarded to the manual provider.
        pending: Whether a confirmation is expected or already submitted.
        last_recommendation_error: Reason the last recommendation failed, ``None`` when it worked.
    """

    def __init__(
        self,
        inner: NegotiationDecisionProvider,
        *,
        timeout_seconds: float = DEFAULT_MANUAL_TIMEOUT_SECONDS,
        keep_waiting: bool = True,
    ) -> None:
        """Create one confirming provider around the agent provider.

        ``keep_waiting`` controls the human window only: the local window is an observation budget
        and never ends the negotiation. It defaults to the A2A-T behaviour.
        """
        self._inner = inner
        self._manual = ManualDecisionProvider(
            timeout_seconds=timeout_seconds,
            keep_waiting=keep_waiting,
        )
        self._sink: Callable[[NegotiationDecision | None, NegotiationProposeView, Any], None] | None = None
        self._last_recommendation_error: str | None = None

    @property
    def last_recommendation_error(self) -> str | None:
        """Reason the last recommendation failed, ``None`` when it produced a decision."""
        return self._last_recommendation_error

    @property
    def timeout_seconds(self) -> float:
        """Human wait budget in seconds."""
        return self._manual.timeout_seconds

    @property
    def pending(self) -> bool:
        """Whether a confirmation is expected or already submitted."""
        return self._manual.pending

    @property
    def structurer(self) -> AdkDecisionProvider | None:
        """The inner ADK provider when this confirmation wraps one, else ``None``."""
        return self._inner if isinstance(self._inner, AdkDecisionProvider) else None

    def set_recommendation_sink(
        self,
        sink: Callable[[NegotiationDecision | None, NegotiationProposeView, Any], None] | None,
    ) -> None:
        """Install the callback invoked before the human wait.

        The callback receives the agent recommendation, or ``None`` when the recommendation failed;
        :attr:`last_recommendation_error` carries the reason in that case.
        """
        self._sink = sink

    def set_wait_sink(self, sink: Callable[[DecisionTimeoutError], None] | None) -> None:
        """Install the callback invoked when a local wait window expires (advisory only)."""
        self._manual.set_wait_sink(sink)

    def set_conversation_context(self, conversation_context: str | None) -> None:
        """Forward the conversation context to the inner decision provider."""
        setter = getattr(self._inner, "set_conversation_context", None)
        if callable(setter):
            setter(conversation_context)

    def set_user_request(self, user_request: str | None) -> None:
        """Forward the natural-language request to the inner decision provider."""
        setter = getattr(self._inner, "set_user_request", None)
        if callable(setter):
            setter(user_request)

    def set_current_task_t(self, task_t: str | None) -> None:
        """Forward the dispatched Task-T to the inner decision provider."""
        setter = getattr(self._inner, "set_current_task_t", None)
        if callable(setter):
            setter(task_t)

    def set_decision_basis(self, basis: DecisionBasis | None) -> None:
        """Forward the client decision basis to the inner decision provider."""
        setter = getattr(self._inner, "set_decision_basis", None)
        if callable(setter):
            setter(basis)

    def submit(self, decision: NegotiationDecision) -> None:
        """Hand the engineer's decision to the waiting flow."""
        self._manual.submit(decision)

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Publish the recommendation, then wait for the engineer's decision.

        The card opens only after the recommendation attempt completes. A successful
        recommendation is published as-is; a failed one is published as ``None`` with
        :attr:`last_recommendation_error` set. The engineer can then confirm, override or refuse.
        """
        self._last_recommendation_error = None
        recommendation = await self._recommend(propose, session)
        if self._sink is not None:
            self._sink(recommendation, propose, session)
        return await self._manual.wait_for_operator(propose, session)

    async def _recommend(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision | None:
        """Run one advisory recommendation turn; failures become ``None`` with the reason."""
        try:
            return await self._inner.respond(propose, session)
        except Exception as exc:  # noqa: BLE001 - the engineer is the authority, not the model
            _LOGGER.warning(
                "decision recommendation unavailable: %s: %s",
                type(exc).__name__,
                exc,
            )
            self._last_recommendation_error = f"{type(exc).__name__}: {exc}"
            return None

class ManualDecisionProvider:
    """Decision provider waiting for a decision submitted by a human (Web UI).

    ``submit`` may be called before or while ``respond`` waits. ``keep_waiting`` separates the two
    policies: A2A-T keeps waiting after a window expires and only notifies the page, while the pure
    hop keeps its legacy single-window abort (which it maps to an empty answer and never sends).
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_MANUAL_TIMEOUT_SECONDS,
        keep_waiting: bool = False,
    ) -> None:
        """Create one manual provider with the given decision budget."""
        self._timeout_seconds = timeout_seconds
        self._keep_waiting = keep_waiting
        self._queue: asyncio.Queue[NegotiationDecision] = asyncio.Queue()
        self._waiting = False
        self._on_window_expired: Callable[[DecisionTimeoutError], None] | None = None

    @property
    def timeout_seconds(self) -> float:
        """Decision budget in seconds."""
        return self._timeout_seconds

    @property
    def keep_waiting(self) -> bool:
        """Whether an expired window only notifies the page instead of producing a decision."""
        return self._keep_waiting

    @property
    def pending(self) -> bool:
        """Whether a decision is submitted and not consumed yet, or a decision is expected."""
        return self._waiting or not self._queue.empty()

    def set_wait_sink(self, sink: Callable[[DecisionTimeoutError], None] | None) -> None:
        """Install the callback invoked when a local wait window expires.

        The callback is advisory: a failing observer must not change the wait, so callers catch
        everything it raises.
        """
        self._on_window_expired = sink

    def submit(self, decision: NegotiationDecision) -> None:
        """Hand one decision to the waiting flow."""
        self._queue.put_nowait(decision)

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Wait for the next submitted decision, following the configured timeout policy."""
        if self._keep_waiting:
            return await self.wait_for_operator(propose, session)
        del propose
        self._waiting = True
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=self._timeout_seconds)
        except TimeoutError:
            return NegotiationDecision(
                action="abort",
                rationale=(
                    f"The manual decision for negotiation round {session.round} timed out after "
                    f"{self._timeout_seconds:g}s; the negotiation is aborted."
                ),
            )
        finally:
            self._waiting = False

    async def wait_for_operator(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Wait for a decision, notifying the page after each expired window.

        The wait never ends the run and never produces a protocol decision. With no sink the first
        expired window raises :class:`DecisionTimeoutError`, because silently waiting forever would hide
        a wiring error; the flow turns that into a failed run with nothing sent.
        """
        del propose
        expired_windows = 0
        self._waiting = True
        try:
            while True:
                try:
                    return await asyncio.wait_for(self._queue.get(), timeout=self._timeout_seconds)
                except TimeoutError:
                    expired_windows += 1
                    timeout = DecisionTimeoutError(
                        round_number=session.round,
                        window_seconds=self._timeout_seconds,
                        expired_windows=expired_windows,
                    )
                    if self._on_window_expired is None:
                        raise timeout from None
                    try:
                        self._on_window_expired(timeout)
                    except Exception:  # noqa: BLE001 - observation must not change the wait
                        _LOGGER.warning(
                            "decision wait notification failed",
                            exc_info=True,
                        )
        finally:
            self._waiting = False
