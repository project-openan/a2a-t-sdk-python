"""Confirm-mode answer for the pure A2A form.

The pure hop has no protocol negotiation metadata, so the question and the answer live entirely in
business text. The local OSS Agent decision model reads the question and produces a recommendation;
the page shows the question, the recommendation and its concrete values, and the operator confirms
or edits it. Only the submitted answer leaves the client.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Final

from a2a_t.core.metadata import NegotiationContext
from data_model.models import DecisionBasis, NegotiationDecision, NegotiationProposeView
from data_model.run_constants import MODE_CONFIRM

from ossagent.negotiation.domain.grounding import server_target_rates
from ossagent.negotiation.adapters.manual import ManualDecisionProvider
from ossagent.negotiation.ports import DEFAULT_MANUAL_TIMEOUT_SECONDS, NegotiationDecisionProvider
from ossagent.negotiation.domain.pure.policy import render_pure_answer
from ossagent.a2a.a2at_client.protocol.pure_view import pure_proposal_view

ProposalSink = Callable[[NegotiationProposeView, NegotiationContext], None]
RecommendationSink = Callable[[NegotiationDecision | None, NegotiationProposeView, NegotiationContext], None]
DecisionSink = Callable[[NegotiationDecision, NegotiationProposeView, NegotiationContext], None]

#: How many value-less acceptances the client sends before it refuses the negotiation. The vendor
#: never stops asking on its own and proposes no value in a pure-A2A round, so a bare "accept"
#: changes nothing: after this many rounds the client has to terminate explicitly.
MAX_VALUE_LESS_ACCEPTS: Final[int] = 3

#: Explicit refusal sent when no concrete value is available. It names the conflict so the vendor
#: can read it as a refusal instead of another acceptance.
NO_ADJUSTMENT_TEXT: Final[str] = (
    "No adjustment is possible: the guaranteed rate and the outage duration cannot both be met, "
    "and no new value is available from this client. Please terminate the task."
)

_LOGGER = logging.getLogger(__name__)


class PureConfirmationAnswer:
    """Answer one pure A2A question after a human confirms the local recommendation.

    The object is the runtime's ``pure_answer`` callback and its manual provider: the Web UI's
    decision endpoint calls :meth:`submit` with the operator's structured decision.
    """

    def __init__(
        self,
        *,
        mode: str,
        timeout_seconds: float = DEFAULT_MANUAL_TIMEOUT_SECONDS,
        max_rounds: int = 3,
        recommender: NegotiationDecisionProvider | None = None,
    ) -> None:
        """Create one confirmation answer for the given run mode.

        ``recommender`` is the local OSS Agent decision model. In confirm mode it produces the
        advisory answer; the operator still submits the decision that is sent. The wait follows the
        same policy as the A2A-T manual provider: an expired observation window is reported to the
        page and never ends the run or the downstream Task.
        """
        self._mode = mode
        self._max_rounds = max_rounds
        self._recommender = recommender
        self._manual = ManualDecisionProvider(
            timeout_seconds=timeout_seconds,
            keep_waiting=True,
        )
        self._proposal_sink: ProposalSink | None = None
        self._recommendation_sink: RecommendationSink | None = None
        self._decision_sink: DecisionSink | None = None
        self._last_recommendation_error: str | None = None
        #: The operator's own words for the next answer. A pure A2A answer is one plain text, so a
        #: typed answer is sent verbatim instead of a re-rendered Task-T summary.
        self._answer_text: str | None = None
        #: Questions answered so far; the fallback round of a peer that does not number them.
        self._rounds = 0
        #: Consecutive acceptances that carried no value and accepted nothing concrete.
        self._value_less_accepts = 0

    @property
    def last_recommendation_error(self) -> str | None:
        """Why the relayed recommendation is empty (suppressed or unavailable), else ``None``."""
        return self._last_recommendation_error

    @property
    def timeout_seconds(self) -> float:
        """Confirmation budget in seconds."""
        return self._manual.timeout_seconds

    @property
    def pending(self) -> bool:
        """Whether a confirmation is expected or already submitted."""
        return self._manual.pending

    def submit(self, decision: NegotiationDecision) -> None:
        """Hand the operator's decision to the waiting answer."""
        self._manual.submit(decision)

    def set_proposal_sink(self, sink: ProposalSink | None) -> None:
        """Install the callback that records/publishes the relayed question."""
        self._proposal_sink = sink

    def set_recommendation_sink(self, sink: RecommendationSink | None) -> None:
        """Install the callback that publishes the recommendation before the human wait."""
        self._recommendation_sink = sink

    def set_decision_sink(self, sink: DecisionSink | None) -> None:
        """Install the callback that records the submitted decision."""
        self._decision_sink = sink

    def set_wait_sink(self, sink: Callable[[object], None] | None) -> None:
        """Install the expired-window observer of the human wait."""
        self._manual.set_wait_sink(sink)

    def set_user_request(self, user_request: str | None) -> None:
        """Forward the operator request to the local recommender."""
        self._forward("set_user_request", user_request)

    def set_decision_basis(self, basis: DecisionBasis | None) -> None:
        """Forward the shared decision basis to the local recommender."""
        self._forward("set_decision_basis", basis)

    def set_conversation_context(self, conversation_context: str | None) -> None:
        """Forward the earlier-turn context to the local recommender."""
        self._forward("set_conversation_context", conversation_context)

    def set_apply_client_policy(self, apply_client_policy: bool) -> None:
        """Forward the policy switch when the local recommender supports one."""
        self._forward("set_apply_client_policy", apply_client_policy)

    def _forward(self, name: str, value: object) -> None:
        """Call one optional hook of the local recommender."""
        setter = getattr(self._recommender, name, None)
        if callable(setter):
            setter(value)

    async def _recommend(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision | None:
        """Run one local recommendation turn; failures become ``None`` with the reason."""
        if self._recommender is None:
            self._last_recommendation_error = "No local decision model is configured for this run."
            return None
        try:
            return await self._recommender.respond(propose, session)
        except Exception as exc:  # noqa: BLE001 - the operator is the authority, not the model
            _LOGGER.warning(
                "pure A2A recommendation unavailable: %s: %s",
                type(exc).__name__,
                exc,
            )
            self._last_recommendation_error = f"{type(exc).__name__}: {exc}"
            return None

    def set_answer_text(self, text: str | None) -> None:
        """Use the operator's typed answer as the next downstream text.

        The structured preview exists to inspect what the model understood; the pure hop still
        sends one plain message, and the vendor negotiates in prose ("OK, lower to 2Mbps during the
        outage."). Re-rendering the preview would replace the operator's wording with a Task-T
        summary the vendor did not ask for.
        """
        self._answer_text = text.strip() if isinstance(text, str) and text.strip() else None

    async def __call__(self, event: Mapping[str, object]) -> str:
        """Build the proposal view, wait for the operator, and render the answer text."""
        self._last_recommendation_error = None
        self._rounds += 1
        propose, session = pure_proposal_view(
            event,
            default_max_rounds=self._max_rounds,
            fallback_round=self._rounds,
        )
        if self._proposal_sink is not None:
            self._proposal_sink(propose, session)
        if self._mode == MODE_CONFIRM and self._recommendation_sink is not None:
            recommendation = await self._recommend(propose, session)
            self._recommendation_sink(recommendation, propose, session)
        decision = await self._manual.respond(propose, session)
        if decision.action == "abort" and decision.rationale and "timed out" in decision.rationale:
            # A pure hop has no protocol abort; stop the flow instead of sending the timeout text.
            return ""
        if self._decision_sink is not None:
            self._decision_sink(decision, propose, session)
        typed = self._answer_text
        self._answer_text = None
        if typed:
            self._value_less_accepts = 0
            return typed
        if _is_value_less_accept(decision, propose):
            self._value_less_accepts += 1
            if self._value_less_accepts >= MAX_VALUE_LESS_ACCEPTS:
                _LOGGER.warning(
                    "pure A2A: refusing after %s value-less acceptances; the vendor proposed no "
                    "value and the client has none to give",
                    self._value_less_accepts,
                )
                return NO_ADJUSTMENT_TEXT
        else:
            self._value_less_accepts = 0
        return render_pure_answer(decision)


def _carries_a_value(decision: NegotiationDecision) -> bool:
    """Return whether one decision states a concrete value or an explicit refusal."""
    if decision.action in ("reject", "abort"):
        return True
    return bool(decision.filled_params or decision.counter_params or decision.counter_proposal)


def _is_value_less_accept(decision: NegotiationDecision, propose: NegotiationProposeView) -> bool:
    """Return whether one acceptance agrees to something the question never stated.

    The vendor's pure-A2A question is the fixed sentence ``Not feasible, please confirm``: it names
    no rate and no window, so accepting it changes nothing. A sample-server proposal that states a
    revised plan is different, and a bare accept of it is a complete answer.
    """
    if decision.action != "accept" or _carries_a_value(decision):
        return False
    return not server_target_rates(propose)


__all__ = ["MAX_VALUE_LESS_ACCEPTS", "NO_ADJUSTMENT_TEXT", "PureConfirmationAnswer"]
