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
from data_model.target_grammar import find_windows, parse_rates

from ossagent.negotiation.adapters.prompts import (
    PLACEHOLDER_DECISION_RETRY_PROMPT,
    planned_step_retry_prompt,
    target_correction_retry_prompt,
)
from ossagent.negotiation.domain.grounding import server_alternative_rates
from ossagent.negotiation.domain.manual_answer import (
    is_concession_question,
    is_target_correction_question,
    missing_item_labels,
)
from ossagent.negotiation.domain.policy import ClientPolicy
from ossagent.negotiation.domain.pure.concession import (
    client_known_rates,
    conditions_define_custom_ladder,
    plan_followup_answer,
)
from ossagent.negotiation.domain.pure.policy import is_degenerate_text, render_pure_answer
from ossagent.negotiation.domain.pure.target_correction import plan_overlap_correction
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
        self._conditions_text = ""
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
        #: One corrective model turn per inbound question, shared by the pure guards.
        self._reconsider_used = False

    def set_user_request(self, request_text: str | None) -> None:
        """Keep the operator request the runtime is executing."""
        self._request_text = request_text or ""
        setter = getattr(self._provider, "set_user_request", None)
        if callable(setter):
            setter(request_text)

    def set_decision_basis(self, basis: DecisionBasis | None) -> None:
        """Keep the shared principles and case conditions this reply may ground on."""
        self._basis_text = basis.grounding_text() if basis is not None else ""
        self._conditions_text = (
            basis.client_conditions.strip() if basis is not None else ""
        )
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
        self._reconsider_used = False
        self._rounds += 1
        propose, session = pure_proposal_view(
            event,
            default_max_rounds=self._max_rounds,
            fallback_round=self._rounds,
        )
        if self._proposal_sink is not None:
            self._proposal_sink(propose, session)
        request_text = self._request_text or _provider_text(self._provider)
        if self._apply_client_policy and is_concession_question(propose.content):
            plan = plan_followup_answer(
                request_text,
                propose,
                self._policy,
                self._last_offered_answer(),
                client_conditions=self._conditions_text,
            )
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
        self._set_provider_context(propose)
        decision = await self._provider.respond(propose, session)
        decision, placeholder_notes = _sanitize_decision(decision)
        self.last_guard_notes.extend(placeholder_notes)
        decision = await self._apply_planned_step_guard(decision, propose, session)
        decision = await self._apply_target_correction_guard(decision, propose, session)
        decision = await self._retry_placeholder_decision(decision, propose, session)
        normalized, notes = normalize_pure_decision(
            decision,
            request_text=request_text,
            propose=propose,
            policy=self._policy,
            basis=self._basis_text,
            apply_client_policy=self._apply_client_policy,
        )
        # Keep the guard notes emitted before normalization; the grounding notes append.
        self.last_guard_notes = [*self.last_guard_notes, *notes]
        if not _has_sendable_content(normalized):
            # Never render a contentless decision with the renderer's default affirmative; the
            # ask/skip path explains why the question is unanswered instead.
            text = ""
        elif normalized.action in ("reject", "abort"):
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
        """Keep a plan-less concession moving when the model rejects or does not advance.

        The principles forbid rejecting while a step remains and forbid repeating a value the
        server already rejected, but the model can misread them (yellow-zone run 04754fb3 and the
        repeated case-28 answer). The step is derived deterministically from this request and the
        previous answer; the model gets one corrective turn, then that step is sent.
        ``enforce_planned_step=False`` keeps the bare model decision and records the fact.
        """
        if not is_concession_question(propose.content):
            return decision
        request_text = self._request_text or _provider_text(self._provider)
        previous_answer = self._last_offered_answer()
        baseline_rates = client_known_rates(request_text, previous_answer)
        rejected = decision.action in ("reject", "abort")
        placeholder = not _has_sendable_content(decision)
        repeated = (
            not rejected
            and not placeholder
            and (
                # With an earlier answer, any reply that does not lower the highest rate is a
                # repeated answer. On the first round only a reply that does state rates and
                # fails to move below the requested/derived rate counts; a non-rate answer to
                # another kind of question keeps the model's own content.
                not _answer_advances(decision, baseline_rates)
                if previous_answer is not None
                else bool(_decision_rates(decision))
                and not _answer_advances(decision, baseline_rates)
            )
        )
        if not (rejected or placeholder or repeated):
            return decision
        if server_alternative_rates(propose, client_rates=baseline_rates):
            return decision
        if conditions_define_custom_ladder(self._conditions_text):
            self.last_guard_notes.append(
                "planned-step guard skipped: case conditions define a custom concession ladder"
            )
            return decision
        step = plan_followup_answer(
            request_text,
            propose,
            self._policy,
            previous_answer,
            client_conditions=self._conditions_text,
        )
        if step is None:
            return decision
        if not self._enforce_planned_step:
            self.last_guard_notes.append(
                f"planned-step guard disabled: a step remains: {step.text}"
            )
            return decision
        if rejected:
            self.last_guard_notes.append(
                f"planned-step retry: model rejected while a step remained: {step.text}"
            )
            correction = planned_step_retry_prompt(step.text)
        elif placeholder:
            self.last_guard_notes.append(
                f"placeholder retry: model returned no usable answer while a step remained: "
                f"{step.text}"
            )
            correction = planned_step_retry_prompt(
                step.text,
                reason="returned no usable answer (a placeholder or empty field was removed),",
            )
        else:
            self.last_guard_notes.append(
                f"concession progress guard: model did not advance its previous answer; a step "
                f"remained: {step.text}"
            )
            correction = planned_step_retry_prompt(
                step.text,
                reason="repeated the value this client already sent,",
            )
        reconsider = getattr(self._provider, "reconsider", None)
        retried = await self._reconsider_once(propose, session, correction)
        if retried is not None:
            retried, retry_notes = _sanitize_decision(retried)
            self.last_guard_notes.extend(retry_notes)
            if _retry_advances(retried, baseline_rates):
                if rejected:
                    self.last_guard_notes.append(
                        "planned-step retry: model corrected after the retry"
                    )
                elif placeholder:
                    self.last_guard_notes.append(
                        "placeholder retry: model corrected after the retry"
                    )
                else:
                    self.last_guard_notes.append(
                        "concession progress guard: retry corrected the answer"
                    )
                return retried
        if rejected:
            note = (
                "model still rejected"
                if callable(reconsider)
                else "no reconsider support"
            )
            self.last_guard_notes.append(
                f"planned-step retry: {note}; sent the deterministic step: {step.text}"
            )
        elif placeholder:
            note = (
                "model still returned no usable answer"
                if callable(reconsider)
                else "no reconsider support"
            )
            self.last_guard_notes.append(
                f"placeholder retry: {note}; sent the deterministic step: {step.text}"
            )
        else:
            note = "model still did not advance" if callable(reconsider) else "no reconsider support"
            self.last_guard_notes.append(
                f"concession progress guard: {note}; sent the deterministic step: {step.text}"
            )
        return NegotiationDecision(
            action="counter",
            rationale=step.rationale,
            counter_proposal=step.text,
        )

    async def _apply_target_correction_guard(
        self,
        decision: NegotiationDecision,
        propose: Any,
        session: Any,
    ) -> NegotiationDecision:
        """Give a rejecting model one corrective turn on a correctable overlapping target.

        A target correction is not a concession, so the concession guard skips it. The model
        over-applied grounding and rejected an overlap the request states both rates for
        (yellow-zone/blue-zone case 89). The request yields a deterministic non-overlapping target;
        the model gets one corrective turn, then that correction is sent.
        """
        if decision.action not in ("reject", "abort"):
            return decision
        if not is_target_correction_question(propose.content):
            return decision
        request_text = self._request_text or _provider_text(self._provider)
        correction = plan_overlap_correction(request_text)
        if not self._enforce_planned_step:
            if correction is not None:
                self.last_guard_notes.append(
                    f"target-correction guard disabled: a corrected target is derivable: "
                    f"{correction.text}"
                )
            return decision
        self.last_guard_notes.append(
            "target-correction retry: model rejected a correctable target question"
        )
        retried = await self._reconsider_once(
            propose,
            session,
            target_correction_retry_prompt(correction.text if correction is not None else ""),
        )
        if retried is not None:
            retried, retry_notes = _sanitize_decision(retried)
            self.last_guard_notes.extend(retry_notes)
            if _retry_corrects_target(retried, require_shape=correction is not None):
                self.last_guard_notes.append(
                    "target-correction retry: model corrected after the retry"
                )
                return retried
        if correction is None:
            self.last_guard_notes.append(
                "target-correction retry: model still rejected and no deterministic correction "
                "was derivable"
            )
            return decision
        self.last_guard_notes.append(
            "target-correction retry: model still rejected; sent the deterministic correction: "
            f"{correction.text}"
        )
        return NegotiationDecision(
            action="counter",
            rationale=correction.rationale,
            counter_proposal=correction.text,
        )

    async def _retry_placeholder_decision(
        self,
        decision: NegotiationDecision,
        propose: Any,
        session: Any,
    ) -> NegotiationDecision:
        """Give a contentless non-concession decision one corrective turn."""
        if _has_sendable_content(decision):
            return decision
        if not self._reconsider_used:
            reconsider = getattr(self._provider, "reconsider", None)
            retried = await self._reconsider_once(
                propose, session, PLACEHOLDER_DECISION_RETRY_PROMPT
            )
            if retried is not None:
                retried, retry_notes = _sanitize_decision(retried)
                self.last_guard_notes.extend(retry_notes)
                if _has_sendable_content(retried):
                    self.last_guard_notes.append(
                        "placeholder retry: model corrected after the retry"
                    )
                    return retried
                return retried
            if callable(reconsider):
                self.last_guard_notes.append(
                    "placeholder retry: model still returned no usable answer"
                )
            else:
                self.last_guard_notes.append("placeholder retry: no reconsider support")
        return decision

    async def _reconsider_once(
        self,
        propose: Any,
        session: Any,
        correction: str,
    ) -> NegotiationDecision | None:
        """Run at most one corrective model turn for the current inbound question."""
        if self._reconsider_used:
            return None
        reconsider = getattr(self._provider, "reconsider", None)
        if not callable(reconsider):
            return None
        self._reconsider_used = True
        try:
            return await reconsider(propose, session, correction)
        except Exception as exc:  # noqa: BLE001 - the deterministic fallback owns the reply
            _LOGGER.warning("decision retry failed: %s", exc)
            return None

    def _remember(self, propose: Any, answer: str) -> None:
        """Record what the vendor asked and what this client actually sent."""
        self._history.append((str(propose.content), answer))

    def _last_offered_answer(self) -> str | None:
        """Return the last answer that stated a rate, skipping refusals and questions.

        A refusal rationale or an ask can mention a rate without being an offered target; using it
        as the ladder's starting point would repeat or skip a rung.
        """
        for _question, answer in reversed(self._history):
            stripped = answer.strip()
            if not stripped:
                continue
            if stripped.startswith((_REFUSAL_PREFIX, _ABORT_PREFIX, "Please provide")):
                continue
            if parse_rates(stripped):
                return stripped
        return None

    def _set_provider_context(self, propose: Any) -> None:
        """Give the agent this negotiation's earlier rounds before it decides the next one."""
        context = _render_history(self._history)
        hint = self._repeated_objection_hint(propose)
        if hint:
            blocker = f"{context}\n\n{hint}" if context else hint
            context = blocker
        setter = getattr(self._provider, "set_conversation_context", None)
        if callable(setter):
            setter(context)

    def _repeated_objection_hint(self, propose: Any) -> str:
        """State the repeated-objection fact explicitly when the model must move further."""
        if not is_concession_question(propose.content):
            return ""
        previous_answer = self._last_offered_answer()
        if not previous_answer:
            return ""
        request_text = self._request_text or _provider_text(self._provider)
        if server_alternative_rates(
            propose,
            client_rates=client_known_rates(request_text, previous_answer),
        ):
            return ""
        return (
            "The server raised a feasibility objection without naming a concrete alternative, "
            f"and this client already answered: {previous_answer}\n"
            "That answer did not end the negotiation. Take one further concession step than the "
            "previous answer; never repeat the same value. Answer only the current proposal."
        )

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


#: String fields whose whole-value placeholder must never reach the vendor.
_DECISION_TEXT_FIELDS: Final[tuple[str, ...]] = (
    "rationale",
    "counter_proposal",
    "confirmed_intent",
    "feasibility_summary",
)


def _sanitize_decision(
    decision: NegotiationDecision,
) -> tuple[NegotiationDecision, list[str]]:
    """Drop whole-value placeholders from one decision and record what was dropped."""
    updates: dict[str, object] = {}
    notes: list[str] = []
    for field in _DECISION_TEXT_FIELDS:
        value = getattr(decision, field, None)
        if value is None or (isinstance(value, str) and not is_degenerate_text(value)):
            continue
        if not isinstance(value, str):
            continue
        updates[field] = "" if field == "rationale" else None
        notes.append(f"placeholder {field} dropped: {value.strip()!r}")
    for field in ("filled_params", "counter_params"):
        mapping = getattr(decision, field, None)
        if not isinstance(mapping, Mapping) or not mapping:
            continue
        cleaned: dict[str, object] = {}
        changed = False
        for key, value in mapping.items():
            if isinstance(value, str) and is_degenerate_text(value):
                notes.append(f"placeholder {field}.{key} dropped: {value.strip()!r}")
                changed = True
                continue
            cleaned[key] = value
        if changed:
            updates[field] = cleaned or None
    if not updates:
        return decision, notes
    return decision.model_copy(update=updates), notes


def _has_sendable_content(decision: NegotiationDecision) -> bool:
    """Return whether one sanitized decision carries a concrete answer to send."""
    if decision.action in ("reject", "abort"):
        return not is_degenerate_text(decision.rationale)
    if decision.action == "counter":
        return bool(
            (decision.counter_proposal and not is_degenerate_text(decision.counter_proposal))
            or decision.counter_params
            or decision.filled_params
            or (decision.rationale and not is_degenerate_text(decision.rationale))
        )
    return bool(
        decision.filled_params
        or (
            decision.confirmed_intent
            and not is_degenerate_text(decision.confirmed_intent)
        )
        or (
            decision.feasibility_summary
            and not is_degenerate_text(decision.feasibility_summary)
        )
        or (decision.rationale and not is_degenerate_text(decision.rationale))
    )


def _flatten_text(value: object) -> list[str]:
    """Return every textual fragment of one decision value for rate/window parsing."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        parts: list[str] = []
        for key, item in value.items():
            parts.append(str(key))
            parts.extend(_flatten_text(item))
        return parts
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            parts.extend(_flatten_text(item))
        return parts
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(value)]
    return [] if value is None else [str(value)]


def _decision_texts(decision: NegotiationDecision) -> list[str]:
    """Return every text/structured fragment of one decision."""
    parts = [
        decision.rationale or "",
        decision.counter_proposal or "",
        decision.confirmed_intent or "",
        decision.feasibility_summary or "",
    ]
    parts.extend(_flatten_text(decision.filled_params or {}))
    parts.extend(_flatten_text(decision.counter_params or {}))
    return [part for part in parts if part]


def _decision_rates(decision: NegotiationDecision) -> list[float]:
    """Return every throughput rate stated by one decision."""
    return parse_rates(" ".join(_decision_texts(decision)))


def _answer_advances(
    decision: NegotiationDecision,
    baseline_rates: set[float],
) -> bool:
    """Return whether one answer lowers the highest rate the client currently offers."""
    current_rates = _decision_rates(decision)
    if not current_rates:
        return False
    if not baseline_rates:
        return True
    return max(current_rates) < max(baseline_rates)


def _retry_advances(
    decision: NegotiationDecision,
    baseline_rates: set[float],
) -> bool:
    """Return whether a corrective retry is a concrete answer that moves the target down."""
    if decision.action in ("reject", "abort"):
        return False
    if not _has_sendable_content(decision):
        return False
    return bool(_decision_rates(decision)) and _answer_advances(decision, baseline_rates)


def _retry_corrects_target(
    decision: NegotiationDecision,
    *,
    require_shape: bool,
) -> bool:
    """Return whether a retried target-correction decision carries a corrected target."""
    if decision.action in ("reject", "abort"):
        return False
    if not _has_sendable_content(decision):
        return False
    if not require_shape:
        return True
    text = " ".join(_decision_texts(decision))
    return len(parse_rates(text)) >= 2 and len(find_windows(text)) >= 2


def _render(decision: NegotiationDecision) -> str:
    """Render one sanitized decision as the vendor's free-text answer."""
    return render_pure_answer(decision)


__all__ = [
    "ASK_TEMPLATE",
    "MAX_SERVER_ASKS",
    "REJECT_TEMPLATE",
    "AutoPureAnswer",
    "build_auto_pure_answer",
]
