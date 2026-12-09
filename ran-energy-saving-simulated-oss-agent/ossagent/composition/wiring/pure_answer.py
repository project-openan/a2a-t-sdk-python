"""Pure-A2A answer observation wrappers."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping

from a2a_t.core.metadata import NegotiationContext
from data_model.models import DecisionBasis, NegotiationDecision, NegotiationProposeView

from ossagent.a2a.a2at_client.flow.client_flow import (
    DecisionMadeCallback,
)
from ossagent.a2a.a2at_client.protocol.pure_view import pure_proposal_view


def _configure_pure_answer(
    answer: object,
    *,
    request_text: str,
    decision_basis: DecisionBasis | None,
    apply_client_policy: bool,
    conversation_context: str | None,
) -> None:
    """Hand one run's decision context to its pure-A2A answer.

    A pure answer is the protocol's decision surface, so it needs the same operator request,
    shared principles, case conditions and policy switch the A2A-T decision provider receives.
    Without them an agent-authored A2A reply would be decided with a different ground than the
    A2A-T row of the same batch. An answer object that does not expose a hook is left untouched,
    which keeps the confirmation answer unchanged.
    """
    for setter_name, value in (
        ("set_user_request", request_text),
        ("set_decision_basis", decision_basis),
        ("set_apply_client_policy", apply_client_policy),
        ("set_conversation_context", conversation_context),
    ):
        setter = getattr(answer, setter_name, None)
        if callable(setter):
            setter(value)


class _AnnouncingPureAnswer:
    """Wrap a plain pure answer so every relayed question and decision is reported to the run.

    ``PureConfirmationAnswer`` already publishes through ``set_proposal_sink`` and
    ``set_decision_sink``. Scripted and policy answers do not, which left ``run.proposals`` empty
    and wrote no outbound decision: the tester could not assert the negotiation round and the
    audit stream had only half of each round.

    A pure answer supplies the information the downstream asked for, so it is recorded as an
    ``accept`` decision. That routes through the same decision span and ``negotiation_events``
    writer the A2A-T side uses, which keeps both protocols comparable.

    The wrapper also mirrors the inner answer's ``last_skip_reason`` and ``last_guard_notes``: the
    flow reads the wrapper, so an empty answer keeps its reason and a non-empty answer keeps the
    grounding annotations for the trace.
    """

    def __init__(
        self,
        answer: Callable[[dict[str, object]], str | Awaitable[str]],
        on_decision_requested: Callable[[NegotiationProposeView, NegotiationContext], None],
        max_rounds: int,
        on_decision_made: DecisionMadeCallback | None = None,
    ) -> None:
        """Wrap one plain answer callback."""
        self._answer = answer
        self._on_decision_requested = on_decision_requested
        self._max_rounds = max_rounds
        self._on_decision_made = on_decision_made
        self._rounds = 0
        #: Why the inner answer was empty, empty when it answered.
        self.last_skip_reason = ""
        #: Grounding annotations of the inner answer, empty when nothing was flagged.
        self.last_guard_notes: list[str] = []

    async def __call__(self, event: Mapping[str, object]) -> str:
        """Record the question, delegate the answer and publish the decision it caused."""
        self._rounds += 1
        propose, session = pure_proposal_view(
            event,
            default_max_rounds=self._max_rounds,
            fallback_round=self._rounds,
        )
        self._on_decision_requested(propose, session)
        result = self._answer(dict(event))
        if inspect.isawaitable(result):
            result = await result
        text = result if isinstance(result, str) else ""
        self.last_skip_reason = str(getattr(self._answer, "last_skip_reason", "") or "")
        notes = getattr(self._answer, "last_guard_notes", None)
        self.last_guard_notes = [str(note) for note in notes] if isinstance(notes, list) else []
        if self._on_decision_made is not None and text.strip():
            self._on_decision_made(
                NegotiationDecision(action="accept", rationale=text),
                propose,
                session,
            )
        return text


def _announce_pure_proposals(
    answer: Callable[[dict[str, object]], str | Awaitable[str]],
    on_decision_requested: Callable[[NegotiationProposeView, NegotiationContext], None],
    max_rounds: int,
    on_decision_made: DecisionMadeCallback | None = None,
) -> _AnnouncingPureAnswer:
    """Wrap a plain pure answer with :class:`_AnnouncingPureAnswer`."""
    return _AnnouncingPureAnswer(answer, on_decision_requested, max_rounds, on_decision_made)


