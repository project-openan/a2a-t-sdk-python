"""Standard A2A multi-turn negotiation used by the pure protocol mode.

The pure mode deliberately uses no A2A-T extension. A missing or conflicting target is resolved
through the standard A2A Task lifecycle:

1. the client sends a plain ``message/send``;
2. the server creates a Task and publishes ``INPUT_REQUIRED`` with a question or a proposal;
3. the client sends a new message carrying ``taskId``/``contextId``;
4. the server resumes the Task, executes it, or asks again (up to ``max_rounds``).

The module owns the protocol mechanics. The target policy and its grammar live in
:mod:`testing.mock_ran_agent.pure_target_policy`, so the demo keeps its RAN dataset rules outside this module.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import replace
from typing import Final, Protocol

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution.context import RequestContext
from a2a.types import Message, Task, TaskState, TaskStatus
from a2a_t.core.metadata import TASK_T_EXTENSION_URI
from ossagent.business.served_areas import (
    build_area_proposal_text,
    detect_language,
    match_served_areas,
    normalize_area,
    serves_area,
)
from protocol.messages import build_agent_message, metadata_to_dict

from testing.mock_ran_agent.ems_knowledge import (
    OPERATION_CREATE,
    OPERATION_MODIFY,
    find_region,
)
from testing.mock_ran_agent.pre_task_negotiation import NegotiationOutcome
from testing.mock_ran_agent.pure_target_policy import (
    PURE_PHASE_INFORMATION,
    PURE_PHASE_REGION,
    PURE_PHASE_TARGET,
    PureFinding,
    PureNegotiationState,
    PureTargetPolicy,
)
from testing.mock_ran_agent.request_trace import emit_answer_span

#: Text of a pure A2A request that carries no text at all.
EMPTY_REQUEST_TEXT: Final[str] = "The pure A2A request carries no task description."

#: Metadata namespace of the pure mode. It is sample-local and is not an A2A-T extension.
PURE_METADATA_KEY: Final[str] = "pure"

#: A region mentioned with its keyword ("region A", "区域A"), which is how a plain request names
#: one when the name is not glued to the word.
_REGION_MENTION: Final[re.Pattern[str]] = re.compile(
    r"(?:\b(?:region|area|zone)\b|区域|地区|片区)\s*([A-Za-z0-9][A-Za-z0-9_-]*)",
    re.IGNORECASE,
)

_LOGGER = logging.getLogger("ran_energy_saving.pure_a2a")

def is_standard_a2a_request(context: RequestContext) -> bool:
    """Return whether one inbound request uses the standard A2A lifecycle.

    The A2A-T client both declares the Task-T extension and carries the Task-T metadata; a
    standard A2A client does neither. Either signal is enough to route the request to the
    A2A-T handler, so a client that declares the extension but forgets the metadata still gets
    the A2A-T error message.
    """
    declared = getattr(getattr(context, "call_context", None), "requested_extensions", None) or ()
    if any(str(uri) == TASK_T_EXTENSION_URI for uri in declared):
        return False
    message = context.message
    if message is not None and TASK_T_EXTENSION_URI in metadata_to_dict(message.metadata):
        return False
    return True


class TaskRequestHandlerLike(Protocol):
    """The pre-task handler contract shared by the A2A-T gate and the standard A2A handler."""

    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        """Classify the request and return the executor outcome."""
        ...


class TaskRequestDispatcher:
    """Route one inbound request to the A2A-T gate or the standard A2A handler.

    A single-agent server serves both forms: a request that declares or carries Task-T goes
    through the pre-task gate; everything else gets the standard A2A Task lifecycle.
    """

    def __init__(self, negotiation: TaskRequestHandlerLike, standard: TaskRequestHandlerLike) -> None:
        """Create one dispatcher over the extension and standard entries."""
        self._negotiation = negotiation
        self._standard = standard

    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        """Handle one request with the entry its protocol selects."""
        if is_standard_a2a_request(context):
            return await self._standard.handle(context)
        return await self._negotiation.handle(context)

class PureTaskHandler:
    """Serve the pure A2A entry: initial request, ``INPUT_REQUIRED`` continuation, execution."""

    def __init__(
        self,
        *,
        policy: PureTargetPolicy,
        language: str = "en-US",
        max_rounds: int = 3,
        served_region: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        """Create one pure handler.

        Args:
            policy: business policy deciding missing/conflicting targets and validating answers.
            language: process-level language used to render/parse target separators.
            max_rounds: negotiation round budget.
            served_region: region this deployment serves (``A2AT_SAMPLE_EMS_REGION``). A request
                naming a region outside the served catalog (and outside this region) opens an
                information question, exactly like the A2A-T precheck.
            logger: optional logger.
        """
        self._policy = policy
        self._language = language
        self._max_rounds = max_rounds
        self._served_region = served_region.strip()
        self._logger = logger or _LOGGER
        self._states: dict[str, PureNegotiationState] = {}

    def state_for(self, task_id: str) -> PureNegotiationState | None:
        """Return the in-memory state of one negotiation (test hook)."""
        return self._states.get(task_id)

    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        """Handle one initial or continuation request."""
        current = context.current_task
        if current is not None:
            metadata = pure_metadata(current)
            if metadata.get("kind") == "negotiation":
                return await self._resume(context, current)
            # A follow-up continues a settled Task, but the new message is a new business request:
            # a Modify can introduce an overlap or name a region this deployment does not serve.
            # The A2A-T gate inspects every message the same way, so the pure hop must too.
            text = _message_text(context.message)
            finding = await self._inspect(text)
            if finding is None:
                # A follow-up that passes the checks is the caller's new request for the Task. A
                # Modify updates the existing plan; anything else resumes the Task with the new
                # text instead of answering with the snapshot the generic executor returns.
                if await self._operation(text) == OPERATION_MODIFY:
                    return NegotiationOutcome.modify(context, text, {})
                return NegotiationOutcome.resume(context, text)
            task = self._new_input_required_task(
                context, context.message, text, finding, operation=finding.operation
            )
            self._logger.info(
                "pure follow-up opens a %s negotiation: task=%s", finding.kind, task.id
            )
            return NegotiationOutcome.input_required(task)

        message = context.message
        text = _message_text(message)
        if not text:
            return NegotiationOutcome.short(
                build_agent_message(
                    context_id=context.context_id or "", text=EMPTY_REQUEST_TEXT
                )
            )

        # A Modify continues an existing Task. Reject it before opening any negotiation: a
        # question about a Task that does not exist would only end in a failed modify.
        if await self._operation(text) == OPERATION_MODIFY:
            return NegotiationOutcome.short(
                build_agent_message(
                    context_id=context.context_id or "",
                    text=(
                        "A Modify request must continue an existing WORKING Task; no Task "
                        "was loaded."
                    ),
                )
            )

        finding = await self._inspect(text)
        if finding is None:
            self._logger.info("pure request accepted; handing it to the deterministic executor")
            return NegotiationOutcome.execution(context)

        task = self._new_input_required_task(
            context, message, text, finding, operation=finding.operation
        )
        self._logger.info(
            "pure request opens a %s negotiation: task=%s", finding.kind, task.id
        )
        return NegotiationOutcome.input_required(task)

    async def _inspect(self, text: str) -> PureFinding | None:
        """Return the negotiation this text needs: target first, then the served-region gate.

        The order matches the A2A-T precheck: a target conflict is what the client must answer,
        and only a request whose target is fine is judged on its region.
        """
        operation = await self._operation(text)
        finding = await self._policy.inspect(text, self._language)
        if finding is not None:
            return _with_operation(finding, operation)
        region = self._region_finding(text)
        if region is not None:
            return _with_operation(region, operation)
        return None

    async def _operation(self, text: str) -> str:
        """Return the operation the request asks for, defaulting to Create."""
        return await self._policy.operation_for(text, self._language)

    def _region_retry_or_reject(
        self,
        context: RequestContext,
        task: Task,
        state: PureNegotiationState,
        named: str | None,
    ) -> NegotiationOutcome:
        """Ask the served-area question again, or reject once the round budget is spent."""
        if state.round >= state.max_rounds:
            self._states.pop(task.id, None)
            self._logger.info("pure region negotiation rejected: task=%s", task.id)
            return NegotiationOutcome.rejected(
                _build_rejected_task(
                    context,
                    "The negotiation did not confirm an area this deployment serves within "
                    f"{state.max_rounds} rounds.",
                )
            )
        requested = (
            named
            or find_region(state.original_text, configured_region=self._served_region)
            or state.original_text
        )
        matches = match_served_areas(requested, configured_region=self._served_region)
        question = build_area_proposal_text(requested, matches, self._language)
        state.round += 1
        finding = PureFinding(kind=PURE_PHASE_REGION, question=question, operation=state.operation)
        self._apply_input_required(
            task, state.original_text, finding, state.round, None, state.operation
        )
        return NegotiationOutcome.input_required(task)

    def _resolved_outcome(
        self, context: RequestContext, state: PureNegotiationState, prompt: str
    ) -> NegotiationOutcome:
        """Dispatch a resolved negotiation as Modify or as a resumed execution."""
        if state.operation == OPERATION_MODIFY:
            return NegotiationOutcome.modify(context, prompt, {})
        return NegotiationOutcome.resume(context, prompt)

    def _region_finding(self, text: str) -> PureFinding | None:
        """Return an information question when the text names a region this deployment lacks."""
        requested = _unserved_region(text, self._served_region)
        if requested is None:
            return None
        matches = match_served_areas(requested, configured_region=self._served_region)
        question = build_area_proposal_text(requested, matches, detect_language(text))
        return PureFinding(kind=PURE_PHASE_REGION, question=question)

    def _new_input_required_task(
        self,
        context: RequestContext,
        message: Message | None,
        text: str,
        finding: PureFinding,
        *,
        round_number: int = 1,
        proposal: str | None = None,
        operation: str = OPERATION_CREATE,
    ) -> Task:
        """Build the non-terminal Task carrying one question/proposal."""
        task = new_task_from_user_message(message) if message is not None else Task()
        task.id = context.task_id or str(uuid.uuid4())
        task.context_id = context.context_id or task.id
        self._apply_input_required(task, text, finding, round_number, proposal, operation)
        return task

    def _apply_input_required(
        self,
        task: Task,
        original_text: str,
        finding: PureFinding,
        round_number: int,
        proposal: str | None,
        operation: str = OPERATION_CREATE,
    ) -> None:
        """Write one question/proposal onto an existing Task and refresh the in-memory state."""
        pure = {
            "kind": "negotiation",
            "phase": finding.kind,
            "round": round_number,
            "maxRounds": self._max_rounds,
            "proposal": proposal if proposal is not None else finding.proposal,
            "question": finding.question,
        }
        task.status.state = TaskState.TASK_STATE_INPUT_REQUIRED
        task.status.message.CopyFrom(
            build_agent_message(
                context_id=task.context_id,
                text=finding.question,
                metadata={PURE_METADATA_KEY: pure},
            )
        )
        task.metadata[PURE_METADATA_KEY] = pure
        state = self._states.get(task.id)
        if state is None:
            state = PureNegotiationState(
                task_id=task.id,
                context_id=task.context_id,
                original_text=original_text,
                kind=finding.kind,
                round=round_number,
                max_rounds=self._max_rounds,
                operation=operation,
            )
        state.round = round_number
        state.operation = operation
        state.proposed_target = (
            pure.get("proposal") if isinstance(pure.get("proposal"), str) else None
        )
        self._states[task.id] = state

    async def _resume(self, context: RequestContext, task: Task) -> NegotiationOutcome:
        """Evaluate one continuation message and either ask again or execute."""
        state = self._states.get(task.id)
        if state is None:
            self._logger.warning("pure negotiation state missing for task %s", task.id)
            return NegotiationOutcome.rejected(
                _build_rejected_task(
                    context,
                    "The pure A2A negotiation session is no longer available; please start again.",
                )
            )

        answer = _message_text(context.message)
        emit_answer_span(
            text=answer,
            round_number=state.round,
            max_rounds=state.max_rounds,
            phase=state.kind,
        )
        if state.kind == PURE_PHASE_REGION:
            # The client must confirm an area this deployment serves. The answer is checked
            # against the same catalog as the A2A-T precheck: a reply that names nothing, or still
            # names an unserved area, is not a resolution.
            named = find_region(answer, configured_region=self._served_region)
            if named is not None and serves_area(named, configured_region=self._served_region):
                self._states.pop(task.id, None)
                self._logger.info("pure region negotiation resolved: task=%s", task.id)
                return self._resolved_outcome(
                    context,
                    state,
                    _region_resume_prompt(state.original_text, answer),
                )
            return self._region_retry_or_reject(context, task, state, named)
        resolution = await self._policy.resolve(state, answer, self._language)
        if resolution.kind == "resolved" and resolution.target:
            self._states.pop(task.id, None)
            state.resolved_target = resolution.target
            self._logger.info("pure negotiation resolved: task=%s", task.id)
            return self._resolved_outcome(
                context,
                state,
                _resume_prompt(state.original_text, resolution.target),
            )
        if resolution.kind == "retry":
            state.round += 1
            finding = PureFinding(
                kind="target" if state.kind == "target" else "information",
                question=resolution.question or "Please provide the target again.",
                proposal=resolution.proposal,
                operation=state.operation,
            )
            self._apply_input_required(
                task,
                state.original_text,
                finding,
                state.round,
                resolution.proposal,
                state.operation,
            )
            return NegotiationOutcome.input_required(task)

        self._states.pop(task.id, None)
        reason = resolution.reason or "The pure A2A negotiation was rejected."
        self._logger.info("pure negotiation rejected: task=%s reason=%s", task.id, reason)
        return NegotiationOutcome.rejected(_build_rejected_task(context, reason))

def _with_operation(finding: PureFinding, operation: str) -> PureFinding:
    """Return the finding carrying the request's operation."""
    if finding.operation == operation:
        return finding
    return replace(finding, operation=operation)


def pure_metadata(task: Task) -> dict[str, object]:
    """Return the ``pure`` metadata map of one Task, falling back to its status message."""
    for source in (task.metadata, task.status.message.metadata):
        raw = metadata_to_dict(source).get(PURE_METADATA_KEY)
        if isinstance(raw, Mapping):
            return dict(raw)
    return {}


def _unserved_region(text: str, served_region: str) -> str | None:
    """Return the region ``text`` names that this deployment does not serve, if any.

    A plain request names its region either with the keyword ("region A", "区域A") or as one word
    ("A2ATestRegion3"). The configured region seeds the second form: variants of it
    (``A2ATestRegion2``, ``A2ATestRegion3``) are different regions, while the configured name
    itself is served. Only an unserved name opens the question.
    """
    configured = served_region.strip()
    candidates = [match.group(1) for match in _REGION_MENTION.finditer(text)]
    if configured:
        raw = rf"(?<![A-Za-z0-9_-]){re.escape(configured)}[A-Za-z0-9_-]*"
        candidates.extend(match.group(0) for match in re.finditer(raw, text, re.IGNORECASE))
    # The last named region wins: a multi-region request ends with the region the caller means to
    # act on (the A2A-T slot extraction reads the same last value), and asking about an earlier
    # one would point the client at a region it did not choose.
    for name in reversed(candidates):
        if not normalize_area(name):
            continue
        if serves_area(name, configured_region=configured):
            continue
        return name
    return None


def _region_resume_prompt(original: str, region: str) -> str:
    """Build the planner prompt with the client's region as the authoritative value."""
    return f"{original}\n\nNegotiated region (authoritative): {region}"


def _message_text(message: Message | None) -> str:
    """Return the first non-empty text part of one message."""
    if message is None:
        return ""
    for part in message.parts or ():
        text = getattr(part, "text", None)
        if isinstance(text, str) and text.strip():
            return text.strip()
    return ""

def _resume_prompt(original: str, target: str) -> str:
    """Build the planner prompt with the negotiated target as the authoritative value."""
    return (
        f"{original}\n\n"
        f"Negotiated guaranteed throughput target (authoritative): {target}"
    )


def _build_rejected_task(context: RequestContext, text: str) -> Task:
    """Build the terminal ``REJECTED`` Task of a failed pure negotiation."""
    context_id = context.context_id or ""
    task_id = context.task_id or str(uuid.uuid4())
    status_message = build_agent_message(context_id=context_id, text=text)
    message = context.message
    return Task(
        id=task_id,
        context_id=context_id,
        status=TaskStatus(
            state=TaskState.TASK_STATE_REJECTED,
            message=status_message,
        ),
        history=[message] if message is not None else [],
    )

__all__ = [
    "EMPTY_REQUEST_TEXT",
    "PURE_METADATA_KEY",
    "PURE_PHASE_INFORMATION",
    "PURE_PHASE_TARGET",
    "PureFinding",
    "PureNegotiationState",
    "PureTargetPolicy",
    "PureTaskHandler",
    "TaskRequestDispatcher",
    "TaskRequestHandlerLike",
    "is_standard_a2a_request",
    "pure_metadata",
]
