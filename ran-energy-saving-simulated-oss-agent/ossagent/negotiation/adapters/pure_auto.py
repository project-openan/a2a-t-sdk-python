"""Automatic answer of a direct standard-A2A (pure) negotiation.

The direct hop has no forwarding agent in front of it: the client talks to the vendor EMS itself, and the
vendor negotiates in prose. The answer is built in two tiers:

1. a deterministic plan (:mod:`ossagent.negotiation.domain.pure.concession`) when the terse question has a value the
   request itself implies (a rate-quality term, a bare rate, or a long-outage concession);
2. the ADK decision agent for everything else, normalized and annotated by
   :func:`ossagent.negotiation.domain.pure_guard.normalize_pure_decision` and rendered as free text.

The decision model owns the negotiation content. Grounding is advisory: the guard may normalise a
value's shape and record that no source states it, but it never removes the model's reply. The
tester and the vendor judge the answer. The deterministic ask/reject fallback is reached only when
the decision carries no text at all.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from typing import Any, Final

from data_model.models import DecisionBasis, NegotiationDecision
from data_model.run_constants import PURE_CLIENT_MAX_ROUNDS

from ossagent.negotiation.adapters.prompts import planned_step_retry_prompt
from ossagent.negotiation.domain.grounding import server_target_rates
from ossagent.negotiation.domain.manual_answer import missing_item_labels
from ossagent.negotiation.domain.policy import ClientPolicy
from ossagent.negotiation.domain.pure.concession import plan_followup_answer, plan_pure_answer
from ossagent.negotiation.domain.pure.policy import render_pure_answer
from ossagent.negotiation.domain.pure_guard import normalize_pure_decision
from ossagent.a2a.a2at_client.protocol.pure_view import pure_proposal_view
from ossagent.negotiation.ports import NegotiationDecisionProvider

_LOGGER = logging.getLogger("ran_energy_saving.pure_auto")

#: Questions the client may answer with "please provide the value" before it rejects.
MAX_SERVER_ASKS: Final[int] = 3

#: Free-text request for a value only the server owns.
ASK_TEMPLATE: Final[str] = (
    "Please provide the available value; the request does not state it ({item})."
)

#: Explicit refusal after the server kept asking without providing the value.
REJECT_TEMPLATE: Final[str] = (
    "Reject: {item}; the server did not provide a usable value."
)

#: Rationales that describe our own reading of the question rather than the missing field. They
#: must not be relayed as if the vendor had named the field.
_NAMES_THE_QUESTION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:overlap\w*|ambiguous|contradict\w*|segments?|reject\b)"
    # A refusal for our own reasons is not the name of a value the vendor omitted. "The client
    # has no authority to consolidate ..." made the client ask "please provide the value (that
    # sentence)" (yellow-zone run 6518473d).
    r"|\bno\s+authority\b|\bnot\s+supported\b|\bmultiple\s+regions?\b"
    r"|\b(?:does\s+not|doesn't|no|not|never)\b[^.]{0,80}?"
    r"(?:information items?|task-?t fields?|exact fields?|required items?|specific items?)",
    re.IGNORECASE,
)

#: The vendor asks for one region and lists the several regions of the request in its own words.
#: That sentence names the answer; the client must not ask for it or refuse to choose.
_MULTI_REGION_QUOTED: Final[re.Pattern[str]] = re.compile(
    r"(?:multiple\s+regions?|多个区域)\b[^'\"“”]*['\"“”]([^'\"“”]+)['\"“”]",
    re.IGNORECASE,
)
_MULTI_REGION_PLAIN: Final[re.Pattern[str]] = re.compile(
    r"(?:multiple\s+regions?|多个区域)\b[:\s]+([^.\n]+?)"
    r"(?:\s+are\s+not\s+supported|\s+is\s+not\s+supported|[.;]|$)",
    re.IGNORECASE,
)

#: Separators inside the vendor's own region list.
_LIST_SEPARATORS: Final[re.Pattern[str]] = re.compile(r"\s*(?:,|，|、|;|；|\band\b)\s*", re.IGNORECASE)

#: A rationale is only usable as the name of a missing value when it says something is absent.
#: "The rate exceeds the floor" is a reason to refuse, not a field the server forgot to state.
_MISSING_VALUE_CUE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:missing|absent|omitted|unspecified|unknown"
    r"|not\s+(?:stated?|provided?|listed?|specified?|given?|included?)"
    r"|no\s+\w+)",
    re.IGNORECASE,
)

#: Prefixes of the free-text refusal built from the model's own reason. Pure A2A has no reject
#: performative, so the refusal has to be a sentence; it must not be a canned request for a value.
_REFUSAL_PREFIX: Final[str] = "Reject: "
_ABORT_PREFIX: Final[str] = "Abort: "


class AutoPureAnswer:
    """Answer pure-A2A questions automatically, asking the server for server-owned values.

    The object is the runtime's ``pure_answer`` callback. It also carries the provider hooks the
    runtime uses for the manual preview and for the run's request text, so the ADK prompt and the
    deterministic plan both see the operator's actual words.
    """

    def __init__(
        self,
        provider: NegotiationDecisionProvider,
        policy: ClientPolicy,
        *,
        request_text: str = "",
        max_server_asks: int = MAX_SERVER_ASKS,
        apply_client_policy: bool = True,
        max_rounds: int = PURE_CLIENT_MAX_ROUNDS,
        enforce_planned_step: bool = True,
    ) -> None:
        """Create one automatic answer.

        Args:
            provider: ADK decision provider used when no deterministic plan applies.
            policy: Client acceptance limits.
            request_text: Operator request used for grounding; the runtime keeps it current.
            max_server_asks: Questions answered with "please provide" before the client rejects.
            apply_client_policy: Apply the deterministic concession plan and the explicit client
                floor. A tester agent run passes ``False`` so the agent alone decides, as the
                A2A-T flow does; grounding is advisory in both modes.
            max_rounds: Round budget of the flow, used when the vendor does not number its
                rounds. The decision prompt must state the real budget: the client keeps
                conceding one step per round until it is spent.
            enforce_planned_step: Give a rejecting model one corrective turn when a concession
                step is still available, then send the deterministic step if it rejects again.
                This is a business-rule guard, not the client floor, so it stays on in the
                tester's agent mode; pass ``False`` only to measure the bare model.
        """
        self._provider = provider
        self._policy = policy
        self._request_text = request_text
        self._max_server_asks = max(1, max_server_asks)
        self._apply_client_policy = apply_client_policy
        self._max_rounds = max(1, max_rounds)
        self._enforce_planned_step = enforce_planned_step
        self._basis_text = ""
        self._server_asks = 0
        #: Questions this answer has seen. The real EMS does not number its rounds, so this is
        #: the only source of the round number and it must match the flow's budget.
        self._rounds = 0
        #: ``(question, answer)`` pairs of this negotiation, as actually sent to the vendor.
        self._history: list[tuple[str, str]] = []
        self._proposal_sink: Callable[..., None] | None = None
        self._decision_sink: Callable[..., None] | None = None
        #: Why the last question was left unanswered, empty when an answer was sent. The flow
        #: copies it into the ``answer_unavailable`` trace row so a silent round stays diagnosable.
        self.last_skip_reason: str = ""
        #: Grounding annotations of the last reply. The flow copies them into a trace row; they
        #: never change the reply itself.
        self.last_guard_notes: list[str] = []

    def set_user_request(self, request_text: str | None) -> None:
        """Keep the operator request the runtime is executing."""
        self._request_text = request_text or ""
        setter = getattr(self._provider, "set_user_request", None)
        if callable(setter):
            setter(request_text)

    def set_decision_basis(self, basis: DecisionBasis | None) -> None:
        """Keep the shared principles and case conditions this reply may ground on."""
        self._basis_text = basis.grounding_text() if basis is not None else ""
        setter = getattr(self._provider, "set_decision_basis", None)
        if callable(setter):
            setter(basis)

    def set_apply_client_policy(self, apply_client_policy: bool) -> None:
        """Switch the deterministic plan and client floor of this answer."""
        self._apply_client_policy = apply_client_policy

    def set_conversation_context(self, context: str | None) -> None:
        """Ignore the earlier-run memory block.

        That block describes previous runs of the same conversation, not this negotiation. Mixing
        it into the round history lets the agent treat another run's value as its own earlier
        answer, so only :meth:`_remember` feeds the provider.
        """
        del context

    def set_proposal_sink(self, sink: Callable[..., None] | None) -> None:
        """Keep the proposal observer; every question is announced here."""
        self._proposal_sink = sink

    def set_decision_sink(self, sink: Callable[..., None] | None) -> None:
        """Keep the decision observer for automatic decisions and refusals."""
        self._decision_sink = sink

    async def __call__(self, event: Mapping[str, object]) -> str:
        """Return the free-text answer of one pure-A2A question."""
        self.last_skip_reason = ""
        self.last_guard_notes = []
        self._rounds += 1
        propose, session = pure_proposal_view(
            event,
            default_max_rounds=self._max_rounds,
            fallback_round=self._rounds,
        )
        if self._proposal_sink is not None:
            self._proposal_sink(propose, session)
        request_text = self._request_text or _provider_text(self._provider)
        single = single_region_answer(propose)
        if single is not None:
            # The vendor asked for one region and named the regions itself. The answer is stated by
            # the question; asking for it or refusing to choose answers nothing (run 6518473d).
            region, answer = single
            self._server_asks = 0
            self._announce(
                NegotiationDecision(
                    action="accept",
                    rationale=answer,
                    filled_params={"region": region},
                ),
                propose,
                session,
            )
            self._remember(propose, answer)
            return answer
        if (
            self._apply_client_policy
            and propose.kind in ("feasibility", "target")
            and not server_target_rates(propose)
        ):
            plan = plan_pure_answer(request_text, propose, self._policy)
            if plan is not None:
                self._server_asks = 0
                self._announce(
                    NegotiationDecision(
                        action="counter",
                        rationale=plan.rationale,
                        counter_proposal=plan.text,
                    ),
                    propose,
                    session,
                )
                self._remember(propose, plan.text)
                return plan.text
        self._set_provider_context()
        decision = await self._provider.respond(propose, session)
        decision = await self._apply_planned_step_guard(decision, propose, session)
        normalized, notes = normalize_pure_decision(
            decision,
            request_text=request_text,
            propose=propose,
            policy=self._policy,
            basis=self._basis_text,
            apply_client_policy=self._apply_client_policy,
        )
        # Keep the planned-step notes emitted before normalization; the grounding notes append.
        self.last_guard_notes = [*self.last_guard_notes, *notes]
        if normalized.action in ("reject", "abort"):
            # The pure hop has no reject performative, but the model's refusal is still its
            # answer: send it as text instead of turning it into a server question.
            text = _refusal_text(normalized) or _render(normalized)
        else:
            text = _render(normalized)
        if text.strip():
            self._server_asks = 0
            self._announce(normalized, propose, session)
            self._remember(propose, text)
            return text
        text = self._ask_or_reject(propose, session, normalized, notes)
        self._remember(propose, text)
        return text

    async def _apply_planned_step_guard(
        self,
        decision: NegotiationDecision,
        propose: Any,
        session: Any,
    ) -> NegotiationDecision:
        """Turn a reject into a planned concession step when one is still available.

        The principles forbid rejecting while a step remains, but the model owns the decision and
        can misread them (yellow-zone run 04754fb3). The step is derived deterministically from
        this request and the previous answer; the model gets one corrective turn, then that step
        is sent. ``enforce_planned_step=False`` keeps the bare model decision and records the fact.
        """
        if decision.action not in ("reject", "abort"):
            return decision
        if propose.kind != "feasibility" or server_target_rates(propose):
            return decision
        request_text = self._request_text or _provider_text(self._provider)
        last_answer = self._history[-1][1] if self._history else None
        step = plan_followup_answer(request_text, propose, self._policy, last_answer)
        if step is None:
            return decision
        if not self._enforce_planned_step:
            self.last_guard_notes.append(
                f"planned-step guard disabled: a step remains: {step.text}"
            )
            return decision
        self.last_guard_notes.append(
            f"planned-step retry: model rejected while a step remained: {step.text}"
        )
        reconsider = getattr(self._provider, "reconsider", None)
        if callable(reconsider):
            try:
                retried = await reconsider(
                    propose, session, planned_step_retry_prompt(step.text)
                )
            except Exception as exc:  # noqa: BLE001 - the deterministic step is the fallback
                _LOGGER.warning("planned-step retry failed: %s", exc)
                retried = None
            if retried is not None and _carries_a_plan(retried):
                self.last_guard_notes.append(
                    "planned-step retry: model corrected after the retry"
                )
                return retried
            note = "model still rejected; sent the deterministic step"
        else:
            note = "no reconsider support; sent the deterministic step"
        self.last_guard_notes.append(f"planned-step retry: {note}: {step.text}")
        return NegotiationDecision(
            action="counter",
            rationale=step.rationale,
            counter_proposal=step.text,
        )

    def _remember(self, propose: Any, answer: str) -> None:
        """Record what the vendor asked and what this client actually sent."""
        self._history.append((str(propose.content), answer))

    def _set_provider_context(self) -> None:
        """Give the agent this negotiation's earlier rounds before it decides the next one."""
        setter = getattr(self._provider, "set_conversation_context", None)
        if callable(setter):
            setter(_render_history(self._history))

    def _ask_or_reject(
        self,
        propose: Any,
        session: Any,
        decision: NegotiationDecision,
        notes: list[str],
    ) -> str:
        """Ask the server for the missing value, or refuse after the ask budget.

        The EMS owns the network inventory; the client cannot invent a region, site, RAT or
        frequency. In automatic mode there is no operator to transfer the question to, so the
        client asks the server and, after :data:`MAX_SERVER_ASKS` unanswered questions, refuses
        instead of looping until the run timeout.
        """
        item = _missing_item(propose, decision)
        if item is None:
            if decision.action in ("reject", "abort"):
                # Nothing is missing from the request; the model refused for its own stated reason.
                # Relaying that reason is honest. The old fallback turned every refusal into
                # "please provide the value", which the vendor had just supplied.
                text = _refusal_text(decision)
                if text:
                    self._announce(
                        NegotiationDecision(action=decision.action, rationale=text),
                        propose,
                        session,
                    )
                return text
            # An ungrounded accept/counter with no named missing item has nothing to ask for.
            # Sending nothing is honest, but the reason must survive into the trace.
            reason = "; ".join(note for note in notes if note)
            self.last_skip_reason = (
                f"the model returned {decision.action} and no answer could be sent"
                + (f": {reason}" if reason else "")
            )
            return ""
        self._server_asks += 1
        if self._server_asks < self._max_server_asks:
            text = ASK_TEMPLATE.format(item=item)
            self._announce(
                NegotiationDecision(action="counter", rationale=text, counter_proposal=text),
                propose,
                session,
            )
            return text
        text = REJECT_TEMPLATE.format(item=item)
        self._announce(
            NegotiationDecision(action="reject", rationale=text), propose, session
        )
        return text

    def _announce(
        self,
        decision: NegotiationDecision,
        propose: Any,
        session: Any,
    ) -> None:
        """Record one automatic decision, when the runtime observes decisions."""
        if self._decision_sink is not None:
            self._decision_sink(decision, propose, session)


def build_auto_pure_answer(
    provider: NegotiationDecisionProvider,
    policy: ClientPolicy,
    *,
    request_text: str = "",
    max_server_asks: int = MAX_SERVER_ASKS,
    apply_client_policy: bool = True,
    max_rounds: int = PURE_CLIENT_MAX_ROUNDS,
    enforce_planned_step: bool = True,
) -> AutoPureAnswer:
    """Build the automatic pure-A2A answer callback."""
    return AutoPureAnswer(
        provider,
        policy,
        request_text=request_text,
        max_server_asks=max_server_asks,
        apply_client_policy=apply_client_policy,
        max_rounds=max_rounds,
        enforce_planned_step=enforce_planned_step,
    )


def single_region_answer(propose: Any) -> tuple[str, str] | None:
    """Return the ``(region, answer)`` when the vendor asks for one of the regions it lists.

    The real EMS answers a multi-region request with "Multiple regions 'A,B,C' are not supported.
    Please provide a single energy saving region." The question itself names the candidates, so the
    client has no value to ask for and nothing to refuse: it answers with the last region the
    request names, which is the one a multi-region request ends on (the A2A-T slot extraction reads
    the same last value, yellow-zone run 6518473d).
    """
    content = str(getattr(propose, "content", "") or "")
    if not content:
        return None
    match = _MULTI_REGION_QUOTED.search(content) or _MULTI_REGION_PLAIN.search(content)
    if match is None:
        return None
    names = [
        part.strip(" .;:，；：'\"“”")
        for part in _LIST_SEPARATORS.split(match.group(1))
        if part.strip(" .;:，；：'\"“”")
    ]
    if len(names) < 2:
        return None
    return names[-1], f"The region is {names[-1]}."


def _missing_item(propose: Any, decision: NegotiationDecision) -> str | None:
    """Return the missing item the client may ask the server for, or ``None``.

    Only a value the request leaves absent may become a question. A rationale that describes our
    own reading of the question, or a refusal for another reason, must not be relayed as if the
    vendor had omitted a field.
    """
    labels = missing_item_labels(propose.content)
    if labels:
        return ", ".join(labels)
    rationale = (decision.rationale or "").strip()
    if (
        rationale
        and not _NAMES_THE_QUESTION_PATTERN.search(rationale)
        and _MISSING_VALUE_CUE.search(rationale)
    ):
        return _excerpt(rationale)
    return None


def _refusal_text(decision: NegotiationDecision) -> str:
    """Return the free-text refusal built from the model's own reason."""
    reason = _excerpt((decision.rationale or "").strip(), limit=240)
    if not reason:
        return ""
    prefix = _ABORT_PREFIX if decision.action == "abort" else _REFUSAL_PREFIX
    return f"{prefix}{reason}"


def _excerpt(text: str, limit: int = 160) -> str:
    """Return a sentence of ``text`` no longer than ``limit`` characters.

    A plain prefix cuts words in half ("... the rate target stated in)"), so the cut prefers a
    sentence boundary and otherwise a word boundary.
    """
    normalized = " ".join(text.split())
    if len(normalized) <= limit:
        return normalized
    head = normalized[:limit]
    sentence_end = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
    if sentence_end > 0:
        return head[: sentence_end + 1].strip()
    space = head.rfind(" ")
    return (head[:space] if space > 0 else head).rstrip(",;:，；：") + "…"


def _render_history(history: list[tuple[str, str]]) -> str:
    """Render this negotiation's earlier exchanges for the decision prompt."""
    if not history:
        return ""
    lines = ["Earlier in this negotiation:"]
    for question, answer in history:
        lines.append(f"- The server asked: {question}")
        lines.append(f"  This client answered: {answer}")
    return "\n".join(lines)


def _provider_text(provider: Any) -> str:
    """Return the request text a provider carries for the current hop."""
    getter = getattr(provider, "grounding_text", None)
    return getter() if callable(getter) else ""


def _carries_a_plan(decision: NegotiationDecision) -> bool:
    """Return whether a retried decision states a concrete plan instead of refusing again."""
    if decision.action == "counter":
        return bool(
            decision.counter_proposal or decision.counter_params or decision.filled_params
        )
    if decision.action == "accept":
        return bool(
            decision.filled_params
            or decision.confirmed_intent
            or decision.feasibility_summary
        )
    return False


def _render(decision: NegotiationDecision) -> str:
    """Render one sanitized decision as the vendor's free-text answer."""
    return render_pure_answer(decision)


__all__ = [
    "ASK_TEMPLATE",
    "MAX_SERVER_ASKS",
    "REJECT_TEMPLATE",
    "AutoPureAnswer",
    "build_auto_pure_answer",
    "single_region_answer",
]
