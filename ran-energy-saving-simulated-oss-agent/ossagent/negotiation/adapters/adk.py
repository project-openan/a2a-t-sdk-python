"""ADK-backed negotiation decision provider."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from a2a_t.core.metadata import NegotiationContext
from google.adk.agents import RunConfig
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.apps import App
from google.adk.events import Event as AdkEvent
from google.adk.models.base_llm import BaseLlm
from google.adk.runners import Runner
from google.genai import types
from pydantic import ValidationError
from infra.tracing.adk import TracePlugin
from infra.json_text import iter_json_objects
from infra.model_factory import build_traced_adk_model
from data_model.models import (
    DecisionBasis,
    NegotiationDecision,
    NegotiationProposeView,
    decision_consistency_problem,
)
from data_model.run_constants import PROTOCOL_A2A_T
from infra.tracing.trace import trace_scope

from ossagent.negotiation.domain.manual_answer import asks_for_confirmation
from ossagent.negotiation.domain.policy import ClientPolicy
from ossagent.negotiation.adapters.prompts import (
    _STRING_DECISION_FIELDS,
    _decision_retry_prompt,
    build_decision_instruction,
    build_decision_prompt,
    build_manual_answer_prompt,
    decision_consistency_prompt,
)
from infra.adk_sessions import (
    CLIENT_APP_NAME,
    CLIENT_USER_ID,
    DecisionSessionStore,
    DecisionSessions,
    build_session_service,
    decision_session_prefix,
)
from ossagent.negotiation.adapters.constants import (
    DECISION_MAX_LLM_CALLS,
    DECISION_TOOL_BUDGET_PROMPT,
    DEFAULT_MAX_TOOL_CALLS,
)
from ossagent.negotiation.domain.context import (
    _CONVERSATION_CONTEXT,
    _CURRENT_TASK_T,
    _DECISION_BASIS,
    _UNSET,
    _USER_REQUEST,
)
from ossagent.negotiation.ports import DecisionProviderError

_LOGGER = logging.getLogger("ran_energy_saving.decision_provider")

class AdkDecisionProvider:
    """Decision provider backed by the ``ossagent.negotiation.adapters.model`` model call.

    The provider keeps one ADK session per (run, negotiation) pair, so the model sees the previous
    proposals and decisions of the same negotiation without inheriting another run's history.
    Sessions live in the client database when one is configured and in memory otherwise; a durable
    session stays as an audit record for the configured retention window (see
    :func:`sweep_stale_sessions`). The structured
    ``NegotiationDecision`` is read from the final event's ``output`` when ADK parsed it and from the
    final text content otherwise.
    """

    #: A model answer carries values the flow must ground; an operator answer is authored already.
    #: The flow reads this attribute instead of importing this adapter.
    requires_grounding: bool = True

    def __init__(
        self,
        agent: Any | None = None,
        *,
        model: Any | None = None,
        app_name: str = CLIENT_APP_NAME,
        user_id: str = CLIENT_USER_ID,
        fallback_decision: NegotiationDecision | None = None,
        user_request: str | None = None,
        conversation_context: str | None = None,
        session_db_path: str | None = None,
        agent_factory: Callable[[BaseLlm], Any] | None = None,
        policy: ClientPolicy | None = None,
        max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
        run_id: str = "",
        sessions: DecisionSessions | None = None,
        static_blocks_in_instruction: bool = True,
        protocol: str = PROTOCOL_A2A_T,
    ) -> None:
        """Create one ADK-backed provider.

        Args:
            agent: Pre-built ADK model object; defaults to
                ``ossagent.negotiation.adapters.model.build_decision_model`` with the configured model.
            model: Model override used when ``agent`` is not supplied (the fake model in tests).
            app_name: ADK application name.
            user_id: ADK user id of every decision session.
            fallback_decision: Decision returned when the model output cannot be parsed; ``None``
                raises :class:`DecisionProviderError` instead.
            user_request: Original natural-language request of the run; included in every decision
                prompt so target/feasibility proposals can be resolved without guessing.
            conversation_context: Recent turns of the same client conversation; included in every
                decision prompt so a follow-up keeps the earlier intent.
            session_db_path: Absolute SQLite path of the client database holding the decision
                sessions; ``None`` keeps them in memory. An unopenable path degrades to memory
                with a logged warning (see :func:`build_session_service`).
            agent_factory: builder of the decision model from the configured model, supplied by
                the composition root.
            policy: Static client acceptance policy stated in every decision prompt.
            max_tool_calls: Tool responses one decision turn may consume before the provider asks
                the model for its answer instead of another call.
            run_id: Client run id. It scopes the ADK session id, so two runs that reuse the same
                wire negotiation id never share model history. An empty id gives this provider
                instance a private scope instead of falling back to a process constant.
            sessions: process-level decision session holder. When supplied, every run of the
                process shares one session service; when omitted, this provider builds its own
                (direct construction and unit tests).
            static_blocks_in_instruction: put the run-level facts (original request, dispatched
                Task-T, decision basis, policy) in a dynamic ADK instruction instead of every
                turn's prompt. Earlier turns stay in the per-turn prompt because they change on
                every round; the instruction is not part of the session event log, so a
                multi-round negotiation does not replay the static blocks. Ignored when ``agent``
                is supplied: the provider does not rewrite a caller's agent.
            protocol: interaction protocol the decision will be sent on (``a2a-t`` or ``pure``).
                It selects the reply grammar: an A2A-T answer is a performative, a standard-A2A
                answer is free text. A tester A2A-T row and a pure row share the business basis
                but never the reply action.

        Raises:
            ValueError: when neither ``agent`` nor ``agent_factory`` is supplied.
        """
        built_by_factory = agent is None
        if built_by_factory:
            if agent_factory is None:
                raise ValueError(
                    "AdkDecisionProvider needs an agent or an agent_factory; the OSS Agent "
                    "decision model is part of ossagent.negotiation.adapters."
                )
            agent = agent_factory(build_traced_adk_model(model=model))
        # A caller-supplied agent keeps its own instruction, and an agent that already uses an
        # InstructionProvider cannot be composed safely: both fall back to the legacy prompt.
        # Production builds a plain-string agent here and gets the dynamic one.
        current_instruction = getattr(agent, "instruction", None)
        can_compose = built_by_factory and isinstance(current_instruction, str)
        self._static_blocks_in_instruction = static_blocks_in_instruction and can_compose
        self._base_instruction = current_instruction if can_compose else ""
        if self._static_blocks_in_instruction:
            agent.instruction = self._render_instruction
        # The trace plugin is attached through the ``App`` (the ``plugins=`` runner argument is
        # deprecated). Nothing in the decision path depends on it.
        app = App(name=app_name, root_agent=agent, plugins=[TracePlugin()])
        if sessions is not None:
            store = sessions.get()
        else:
            service, durable = build_session_service(session_db_path)
            store = DecisionSessionStore(service=service, durable=durable)
        # ``auto_create_session`` replaces the previous "remember which ids I created" set: a
        # durable store may already hold the session (a restarted process), and creating it again
        # raises ``AlreadyExistsError``.
        self._runner = Runner(
            app=app,
            app_name=app_name,
            session_service=store.service,
            auto_create_session=True,
        )
        self._user_id = user_id
        # A run is the conversation boundary: the same vendor negotiation id may repeat in another
        # run, so the ADK session id carries the run scope. Without one, this provider instance is
        # the scope; it must never collapse to a process constant.
        self._session_scope = run_id.strip() or uuid.uuid4().hex
        self._fallback = fallback_decision
        self._user_request = user_request
        self._current_task_t: str | None = None
        self._conversation_context = conversation_context
        self._decision_basis: DecisionBasis | None = None
        self._durable_sessions = store.durable
        self._policy = policy
        self._protocol = protocol
        self._max_tool_calls = max(1, max_tool_calls)
        # The invocation-level bound covers the no-tool case the tool budget cannot see: a model
        # that keeps producing non-final events without ever answering.
        has_tools = bool(getattr(agent, "tools", None))
        self._max_llm_calls = (
            max(DECISION_MAX_LLM_CALLS, self._max_tool_calls + 2) if has_tools else DECISION_MAX_LLM_CALLS
        )
        self._tool_calls_this_turn = 0

    @property
    def tool_calls_this_turn(self) -> int:
        """Return how many tool responses the most recent decision turn consumed."""
        return self._tool_calls_this_turn

    def set_conversation_context(self, conversation_context: str | None) -> None:
        """Set the recent-turn block used by the next decision prompts in this task."""
        self._conversation_context = conversation_context
        _CONVERSATION_CONTEXT.set(conversation_context)

    def set_user_request(self, user_request: str | None) -> None:
        """Set the natural-language request used by the next decision prompts in this task."""
        self._user_request = user_request
        _USER_REQUEST.set(user_request)

    def set_current_task_t(self, task_t: str | None) -> None:
        """Set the Task-T this task actually dispatched; ``None`` clears it.

        A Modify run may correct the operator text before sending (for example overlapping time
        windows). The decision model must keep that corrected form, so the flow hands the rendered
        Task-T to the provider before any proposal can arrive.
        """
        self._current_task_t = task_t
        _CURRENT_TASK_T.set(task_t)

    def _current_user_request(self) -> str | None:
        """Return this task's request, falling back to the construction-time value."""
        value = _USER_REQUEST.get()
        if value is _UNSET:
            return self._user_request
        return value if isinstance(value, str) else None

    def _current_dispatched_task_t(self) -> str | None:
        """Return this task's dispatched Task-T, falling back to the instance value."""
        value = _CURRENT_TASK_T.get()
        if value is _UNSET:
            return self._current_task_t
        return value if isinstance(value, str) else None

    def _current_conversation_context(self) -> str | None:
        """Return this task's recent-turn block, falling back to the instance value."""
        value = _CONVERSATION_CONTEXT.get()
        if value is _UNSET:
            return self._conversation_context
        return value if isinstance(value, str) else None

    def set_decision_basis(self, basis: DecisionBasis | None) -> None:
        """Set the client decision basis used by the next prompts in this task."""
        self._decision_basis = basis
        _DECISION_BASIS.set(basis)

    def _current_decision_basis(self) -> DecisionBasis | None:
        """Return this task's decision basis, falling back to the instance value."""
        value = _DECISION_BASIS.get()
        if value is _UNSET:
            return self._decision_basis
        return value if isinstance(value, DecisionBasis) else None

    def _render_instruction(self, _context: ReadonlyContext) -> str:
        """Render the dynamic instruction with this run's constant facts.

        ADK resolves an ``InstructionProvider`` on every model call and does not append it to the
        session events, so the blocks are sent once per call instead of accumulating in history.
        The earlier rounds of the negotiation are per-turn data and stay in the user prompt.
        """
        return build_decision_instruction(
            self._base_instruction,
            protocol=self._protocol,
            user_request=self._current_user_request(),
            current_task_t=self._current_dispatched_task_t(),
            decision_basis=self._current_decision_basis(),
            policy=self._policy,
        )

    def grounding_text(self) -> str:
        """Return the operator text a pure A2A answer may use as a grounding source.

        The pure hop has no structured baseline: the answer is sanitized against the operator's
        original request and the vendor's question only.
        """
        request = self._current_user_request() or ""
        context = self._current_conversation_context() or ""
        return "\n".join(part for part in (request, context) if part.strip())

    @property
    def runner(self) -> Runner:
        """The ADK runner serving the decision agent (test hook)."""
        return self._runner

    @property
    def durable_sessions(self) -> bool:
        """Whether decision sessions are persisted in the client database."""
        return self._durable_sessions

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Run the ADK agent over one proposal and return its structured decision.

        The run is executed under ``trace_scope`` (``client`` role, negotiation context, decision
        agent stage) so its LLM/tool spans are tagged with the negotiation they belong to.
        """
        with trace_scope(
            role="client",
            context_id=propose.context_id or propose.negotiation_id,
            stage="client_decision_agent",
        ):
            return await self._respond(propose, session)

    async def reconsider(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
        correction: str,
    ) -> NegotiationDecision | None:
        """Run one corrective turn in the negotiation's own ADK session.

        The pure planned-step guard calls this after a reject that still has a concession step:
        the same session already holds the model's own reject, so it can correct itself without a
        second explanation. ``None`` means the retry produced no usable decision; the caller then
        sends the deterministic step instead.
        """
        if not isinstance(correction, str) or not correction.strip():
            return None
        with trace_scope(
            role="client",
            context_id=propose.context_id or propose.negotiation_id,
            stage="client_decision_agent",
        ):
            try:
                final_event = await self._run_turn(
                    self._session_id(propose.negotiation_id), correction
                )
            except DecisionProviderError as exc:
                _LOGGER.warning("planned-step retry could not run: %s", exc)
                return None
        if final_event is None:
            return None
        parsed = _decision_from_event(final_event)
        decision = parsed.decision
        if decision is None:
            _log_unparseable_decision("planned-step retry", final_event, parsed.problem)
            return None
        if decision_consistency_problem(decision) is not None:
            _LOGGER.warning("planned-step retry stayed self-contradictory")
            return None
        return decision

    async def _respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Run the decision agent and parse its structured decision."""
        session_id = self._session_id(propose.negotiation_id)
        # The runner creates the session on first use (``auto_create_session``) and reuses it on
        # later rounds, so the agent still sees the previous proposals of this negotiation.
        conversation_context = self._current_conversation_context()
        # Field evidence for a multi-round reply: prove that the earlier rounds actually reach the
        # per-turn prompt instead of relying on the session event history alone.
        _LOGGER.debug(
            "decision round %s conversation context: %s",
            session.round,
            (conversation_context or "")[:80],
        )

        final_event = await self._run_turn(
            session_id,
            build_decision_prompt(
                propose,
                session,
                protocol=self._protocol,
                user_request=self._current_user_request(),
                current_task_t=self._current_dispatched_task_t(),
                conversation_context=conversation_context,
                decision_basis=self._current_decision_basis(),
                policy=self._policy,
                include_static_blocks=not self._static_blocks_in_instruction,
            ),
        )
        if final_event is None:
            # An empty generation can arrive as no event at all. Give the model the same single
            # corrective turn an unparseable answer gets before failing the decision.
            final_event = await self._run_turn(
                session_id,
                _decision_retry_prompt("the model returned no response"),
            )
            if final_event is None:
                return self._fallback_or_raise("The ADK agent produced no final response.")

        parsed = _decision_from_event(final_event)
        decision = parsed.decision
        problem = (
            decision_consistency_problem(decision) if decision is not None else None
        )
        if decision is not None and problem is None:
            return decision
        if decision is None:
            _log_unparseable_decision("decision model", final_event, parsed.problem)
            retry_prompt = _decision_retry_prompt(parsed.problem)
        else:
            _LOGGER.warning("decision model returned a self-contradictory decision: %s", problem)
            retry_prompt = decision_consistency_prompt(self._protocol)

        # One corrective turn in the same ADK session is much cheaper than failing the run: a live
        # gateway may drop ``response_format``, and a model can slip between action and fields after
        # reasoning correctly. If the retry is still unusable, the caller gets the error.
        retry_event = await self._run_turn(session_id, retry_prompt)
        retried_parsed = _DecisionParse(None)
        if retry_event is not None:
            retried_parsed = _decision_from_event(retry_event)
            retried = retried_parsed.decision
            retried_problem = (
                decision_consistency_problem(retried) if retried is not None else None
            )
            if retried is not None and retried_problem is None:
                return retried
            if retried is None:
                _log_unparseable_decision(
                    "decision retry", retry_event, retried_parsed.problem
                )
            else:
                _LOGGER.warning(
                    "decision retry stayed self-contradictory: %s", retried_problem
                )
        if problem is not None:
            return self._fallback_or_raise(
                "The ADK agent produced a self-contradictory NegotiationDecision "
                f"({problem})."
            )
        detail = retried_parsed.problem or parsed.problem
        suffix = f" ({detail})" if detail else ""
        return self._fallback_or_raise(
            f"The ADK agent produced no parseable NegotiationDecision{suffix}."
        )

    async def structure_answer(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
        answer: str,
    ) -> NegotiationDecision | None:
        """Structure one engineer's manual answer into a ``NegotiationDecision``.

        Returns ``None`` when the model cannot produce a usable decision. The caller shows the
        result as a preview; this method never submits anything on its own.
        """
        if not isinstance(answer, str) or not answer.strip():
            return None
        with trace_scope(
            role="client",
            context_id=propose.context_id or propose.negotiation_id,
            stage="client_manual_answer",
        ):
            return await self._structure_answer(propose, session, answer)

    async def _structure_answer(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
        answer: str,
    ) -> NegotiationDecision | None:
        """Run the decision agent over the proposal plus the engineer's manual answer."""
        # A separate session keeps the manual-answer turn from being replayed as an automatic
        # decision turn on the next proposal; the negotiation id still scopes the audit trace.
        session_id = f"{self._session_id(propose.negotiation_id)}-manual-answer-{session.round}"
        try:
            final_event = await self._run_turn(
                session_id,
                build_manual_answer_prompt(
                    propose,
                    session,
                    answer,
                    protocol=self._protocol,
                    user_request=self._current_user_request(),
                    conversation_context=self._current_conversation_context(),
                    include_static_blocks=not self._static_blocks_in_instruction,
                ),
            )
            if final_event is None:
                return None
            parsed = _decision_from_event(final_event)
            decision = parsed.decision
            if decision is None:
                retry_event = await self._run_turn(
                    session_id, _decision_retry_prompt(parsed.problem)
                )
                if retry_event is not None:
                    decision = _decision_from_event(retry_event).decision
        except DecisionProviderError as exc:
            # Structuring a manual answer is a best-effort preview; the engineer's own text is
            # still submitted. A model error must not turn the preview into a failed request.
            _LOGGER.warning("manual answer could not be structured: %s", exc)
            return None
        return _validated_manual_decision(propose, decision)

    async def _run_turn(self, session_id: str, text: str) -> AdkEvent | None:
        """Run one user turn in an existing session and return its final event."""
        self._tool_calls_this_turn = 0
        final_event: AdkEvent | None = None
        exhausted = False
        async with aclosing(self._run_turn_events(session_id, text)) as events:
            async for event in events:
                if _is_tool_response(event):
                    self._tool_calls_this_turn += 1
                    if self._tool_calls_this_turn >= self._max_tool_calls:
                        exhausted = True
                        break
                if event.is_final_response():
                    final_event = event
        if not exhausted:
            _raise_on_model_error(final_event)
            return final_event
        _LOGGER.warning(
            "decision agent consumed %d tool responses without answering; forcing a final answer",
            self._tool_calls_this_turn,
        )
        # One forced turn in the same session: the model already has every tool result it asked
        # for, so the only remaining move is the decision itself. A tool response here is ignored
        # rather than looped on; the caller's fallback handles a model that still refuses.
        async with aclosing(self._run_turn_events(session_id, DECISION_TOOL_BUDGET_PROMPT)) as events:
            async for event in events:
                if _is_tool_response(event):
                    break
                if event.is_final_response():
                    final_event = event
        _raise_on_model_error(final_event)
        return final_event

    def _run_turn_events(self, session_id: str, text: str) -> AsyncGenerator[AdkEvent, None]:
        """Return the raw ADK event stream of one user turn."""
        return self._runner.run_async(
            user_id=self._user_id,
            session_id=session_id,
            new_message=types.Content(role="user", parts=[types.Part(text=text)]),
            run_config=RunConfig(max_llm_calls=self._max_llm_calls),
        )

    def _session_id(self, negotiation_id: str) -> str:
        """Return the ADK session id of one negotiation session of this run."""
        return f"{decision_session_prefix(self._session_scope)}{negotiation_id}"

    def _fallback_or_raise(self, message: str) -> NegotiationDecision:
        """Return the configured fallback decision or raise a provider error."""
        if self._fallback is not None:
            return self._fallback
        raise DecisionProviderError(message)


def _raise_on_model_error(event: AdkEvent | None) -> None:
    """Raise named model error carried by a final event, if any.

    ADK treats an error response as a normal final event (``is_final_response()`` is true for a
    non-partial event with ``error_code``). Such an event is not a formatting mistake: a corrective
    turn cannot fix a token limit or an empty generation, and reporting it as "no decision"
    hides the real cause from the run error.
    """
    if event is None or not event.error_code:
        return
    detail = f": {event.error_message}" if event.error_message else ""
    raise DecisionProviderError(f"The ADK model failed ({event.error_code}){detail}")


def _is_tool_response(event: AdkEvent) -> bool:
    """Return whether one ADK event carries the result of a tool call."""
    content = event.content
    if content is None:
        return False
    return any(part.function_response is not None for part in content.parts or ())


def _log_unparseable_decision(label: str, event: AdkEvent, problem: str = "") -> None:
    """Log why a model turn yielded no decision, plus its raw text (truncated).

    The validation detail is the actionable part and must not be truncated: in the live run it
    named ``confirmed_intent`` while the first 300 raw characters stopped before that field. Only
    the raw copy is capped.
    """
    reason = f" ({problem})" if problem else ""
    raw = _event_text(event)
    if raw:
        _LOGGER.warning("%s returned no usable NegotiationDecision%s: %s", label, reason, raw[:300])
    else:
        _LOGGER.warning("%s returned no usable NegotiationDecision%s", label, reason)


def _event_text(event: AdkEvent) -> str:
    """Return the text content of one ADK final event."""
    content = event.content
    if content is None:
        return ""
    return " ".join(
        part.text for part in content.parts or () if part.text and not part.thought
    ).strip()


def _validated_manual_decision(
    propose: NegotiationProposeView,
    decision: NegotiationDecision | None,
) -> NegotiationDecision | None:
    """Return the structured decision only when it can actually answer the proposal kind.

    An information answer must become an Accept carrying the supplied values; a counter text is
    not merged by the sample server, so returning it would loop the negotiation. A question that
    only asks the client to confirm a plan is the exception: the answer is the agreement itself and
    carries no Task-T value. A target or feasibility counter must carry a concrete plan (or at
    least the engineer's proposal text).
    """
    if decision is None:
        return None
    kind = propose.kind
    if kind == "information":
        if decision.action == "counter":
            return None
        if (
            decision.action == "accept"
            and not decision.filled_params
            and not asks_for_confirmation(propose.content)
        ):
            return None
    elif kind in {"target", "feasibility"}:
        if decision.action == "counter" and not (decision.counter_params or decision.counter_proposal):
            return None
    return decision


@dataclass(frozen=True)
class _DecisionParse:
    """One model turn read as a decision, or the reason it could not be read."""

    decision: NegotiationDecision | None
    problem: str = ""


def _decision_from_event(event: AdkEvent) -> _DecisionParse:
    """Read a ``NegotiationDecision`` from one ADK final event's declared content.

    ADK only hands back a parsed object when the agent sets ``output_key``; this agent does not,
    so the response is read from the final text. Thought parts are reasoning, not the answer, and
    are never scanned.

    ``problem`` explains a turn that carried a decision-shaped object the schema rejected (for
    example a ``confirmed_intent`` object). It is kept so the retry prompt and the final error can
    name the actual field instead of reporting a generic "no JSON".
    """
    content = event.content
    if content is None:
        return _DecisionParse(None, "the final response carried no content")
    problem = ""
    for part in content.parts or ():
        if not part.text or part.thought:
            continue
        parsed = _parse_decision_json(part.text)
        if parsed.decision is not None:
            return parsed
        problem = parsed.problem or problem
    return _DecisionParse(None, problem)


def _parse_decision_json(text: str) -> _DecisionParse:
    """Parse one JSON decision text, tolerating code fences and surrounding prose."""
    problem = ""
    for payload, _raw in iter_json_objects(text):
        parsed = _parse_decision_payload(payload)
        if parsed.decision is not None:
            return parsed
        problem = parsed.problem or problem
    return _DecisionParse(None, problem)


def _parse_decision_payload(payload: Mapping[str, object]) -> _DecisionParse:
    """Validate one object after the narrow shape tolerance of :func:`_normalized_payload`."""
    try:
        return _DecisionParse(
            NegotiationDecision.model_validate(_normalized_payload(payload))
        )
    except ValidationError as exc:
        return _DecisionParse(None, _validation_problem(exc))


def _normalized_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Unwrap a single-value object in a string field, when doing so is unambiguous.

    A live model sometimes copies ``filled_params`` into ``confirmed_intent`` /
    ``feasibility_summary``. When the object has exactly one string value, that value *is* the
    string the schema asked for. If ``filled_params`` carries the same key with a different value,
    the turn states two different plans; it is left invalid so the error names the field instead of
    silently choosing one.
    """
    normalized = dict(payload)
    filled = payload.get("filled_params")
    filled_map = filled if isinstance(filled, Mapping) else {}
    for field in _STRING_DECISION_FIELDS:
        value = normalized.get(field)
        if not isinstance(value, Mapping) or len(value) != 1:
            continue
        key, only = next(iter(value.items()))
        if not isinstance(only, str) or not only.strip():
            continue
        if key in filled_map:
            existing = filled_map[key]
            if not isinstance(existing, str) or existing.strip() != only.strip():
                continue
        normalized[field] = only.strip()
    return normalized


def _validation_problem(exc: ValidationError) -> str:
    """Render the first few validation errors as field + message + actual type."""
    errors = exc.errors()
    if not errors:
        return str(exc)
    parts: list[str] = []
    for error in errors[:3]:
        location = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
        message = str(error.get("msg") or "invalid value")
        value = error.get("input")
        parts.append(f"field '{location}': {message} (got {type(value).__name__})")
    return "; ".join(parts)


