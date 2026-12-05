"""Models, protocols and callbacks of the A2A client flow."""


import inspect
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from a2a.client.client import ClientCallContext
from a2a.types import (
    SendMessageRequest,
    StreamResponse,
)
from a2a_t.core.errors.exceptions import PromptGenerationError
from a2a_t.core.metadata import (
    MetadataContent,
    NegotiationContext,
)
from a2a_t.negotiation.content import (
    NegotiationEndingData,
)
from data_model.negotiation_kind import (
    NegotiationKind,
)
from data_model.models import (
    NegotiationDecision,
    NegotiationProposeView,
)
from data_model.run_constants import FINAL_STATE_INCOMPLETE

from ossagent.a2a.a2at_client.protocol.constants import RATE_TARGET_FIELD
from ossagent.a2a.a2at_client.protocol.errors import ClientFlowError

_LOGGER = logging.getLogger("ran_energy_saving.client_flow")

__all__ = [
    "ClientFlowError",
    "ClientFlowResult",
    "ClientTransport",
    "CorrectionRequest",
    "PromptClient",
    "RATE_TARGET_FIELD",
    "SendMessageClient",
    "TaskValidation",
    "scripted_correction",
]


@dataclass(frozen=True)
class TaskValidation:
    """Pre-send evidence of one Task-T.

    The client no longer calls the SDK content validation. The block verdict now comes from the
    slot extraction (``slot.*``) and the passing verdict is the local evidence that the Task-T was
    generated. ``filled`` carries the values the client reads back from the rendered prompt; the
    accept refill uses them as its baseline.
    """

    verdict: str
    negotiation_kind: NegotiationKind | None
    errors: list[dict[str, object]]
    reason: str | None
    duration_ms: int
    filled: Mapping[str, object] = field(default_factory=dict)
    #: Kept in the trace shape for the tester and the presentation card; a local check is always 1.
    attempts: int = 1
    #: ``local`` for a read-back verdict, empty for a slot-extraction block.
    source: str = ""


@dataclass(frozen=True)
class CorrectionRequest:
    """One blocked gate waiting for a corrected operator request.

    The gate is a phase of every A2A-T run, so a block does not end the run by itself: the
    operator may repair the request and continue the same run. This object carries the evidence
    the operator needs (what was blocked and why) to produce the correction.
    """

    #: The request the run is currently executing (the operator's original text on attempt 1).
    user_request: str
    #: 1-based gate attempt; a correction is only accepted for the first.
    attempt: int
    #: ``blocked``; a gate never asks for a correction on a passing/negotiable verdict.
    verdict: str
    #: Stable error reason (``content.param_missing``, ``slot.constraint_violated``, ...).
    reason: str
    #: Structured slot errors of the blocked attempt.
    slot_errors: tuple[dict[str, object], ...]
    #: The Task-T that failed the gate; empty when extraction failed before a Task-T existed.
    prompt_text: str


#: Callback returning the operator's corrected request, or ``None`` to end the run blocked.
CorrectionProvider = Callable[[CorrectionRequest], Awaitable[str | None]]


def scripted_correction(text: str) -> CorrectionProvider:
    """Return a provider that answers the first gate with one fixed corrected request.

    The tester replays a corpus replacement request; it is not an operator, so the answer is a
    value, not an interaction. The flow itself bounds the correction to one attempt.
    """

    corrected = text.strip()

    async def provider(request: CorrectionRequest) -> str | None:
        del request
        return corrected or None

    return provider


def _attempt_title(base: str, attempt: int) -> str:
    """Return a trace title that names the attempt the span belongs to.

    A blocked gate and the re-render its correction triggers share one run, and the spans can
    start in the same millisecond, so readers cannot rely on ordering alone. Naming the attempt
    keeps the timeline readable without changing any span kind.
    """
    suffix = " (corrected)" if attempt > 1 else ""
    return f"{base} · attempt {attempt}{suffix}"


def _generation_task_validation(error: PromptGenerationError) -> TaskValidation | None:
    """Turn a business slot-extraction failure into a blocked validation the operator can repair.

    A ``slot.*`` failure happens before any Task-T exists, so there is nothing to send and no
    protocol negotiation to start; the operator edits the request and retries. Infrastructure
    failures (no failed slot parameters) keep propagating instead of being misreported as input
    problems the operator could fix.
    """
    errors = [
        {
            "slotName": item.slot_name,
            "code": str(item.code),
            "message": item.message,
            "facts": dict(item.facts or {}),
        }
        for item in error.failed_parameters
    ]
    if not errors:
        return None
    return TaskValidation("blocked", None, errors, str(error.code_str), 0)


async def _resolve_intent_fields(
    intent_fields: Mapping[str, object] | Awaitable[Mapping[str, object]] | None,
) -> Mapping[str, object] | None:
    """Resolve the intent layer's fields, awaiting a concurrent intent read when one is passed.

    The intent layer is best effort: a read that failed or timed out leaves the run without
    intent fields, never with a failed run. The runtime's own processor already degrades to a raw
    reading, so this guard only covers a task that was cancelled or raised.
    """
    if intent_fields is None or isinstance(intent_fields, Mapping):
        return intent_fields
    if not inspect.isawaitable(intent_fields):
        return None
    try:
        return await intent_fields
    except Exception as error:  # noqa: BLE001 - the intent layer must not break the run
        _LOGGER.warning("intent fields unavailable; continuing without them: %s", error)
        return None


def _merge_initial_filled(
    validation: TaskValidation | None,
    intent_fields: Mapping[str, object] | None,
) -> dict[str, object]:
    """Return the operator-derived baseline of an accept refill.

    The SDK extraction is authoritative; the intent layer fills the values the extraction could
    not provide (a raw-intent run has no intent, so the extraction is the only source).
    """
    merged = dict(intent_fields or {})
    if validation is not None:
        for key, value in validation.filled.items():
            if value is not None and not (isinstance(value, str) and not value.strip()):
                merged[key] = value
    return merged


class PromptClient(Protocol):
    """The ``A2ATClient`` surface the flow uses (also implemented by test fakes)."""

    def generate_task_prompt_from_text(self, text: str, template_uri: str) -> MetadataContent: ...

    def generate_task_prompt_from_data_with_schema(
        self,
        data: Mapping[str, object],
        schema: Mapping[str, object],
        template_uri: str,
    ) -> MetadataContent: ...

    def generate_negotiation_accept_prompt_from_text(
        self, text: str | None, context: NegotiationContext, template_uri: str
    ) -> MetadataContent: ...

    def generate_negotiation_accept_prompt_from_data(
        self, data: NegotiationEndingData, template_uri: str
    ) -> MetadataContent: ...

    def generate_negotiation_reject_prompt_from_text(
        self, text: str | None, context: NegotiationContext, template_uri: str
    ) -> MetadataContent: ...

    def generate_negotiation_abort_prompt_from_text(
        self, text: str | None, context: NegotiationContext, template_uri: str
    ) -> MetadataContent: ...

    def generate_negotiation_propose_prompt_from_text(
        self, text: str | None, context: NegotiationContext, template_uri: str
    ) -> MetadataContent: ...


class SendMessageClient(Protocol):
    """Minimal a2a-sdk client surface: one async-iterator ``send_message`` call per exchange."""

    def send_message(
        self,
        request: SendMessageRequest,
        *,
        context: ClientCallContext,
    ) -> AsyncIterator[StreamResponse]: ...


#: Observer invoked immediately after a provider returns its decision.
DecisionMadeCallback = Callable[[NegotiationDecision, NegotiationProposeView, NegotiationContext], None]


class ClientTransport(Protocol):
    """Send one request and return its normalized events up to the first stop point."""

    async def send(
        self,
        request: SendMessageRequest,
        call_context: ClientCallContext,
    ) -> list[dict[str, object]]: ...


@dataclass
class ClientFlowResult:
    """Outcome of one client flow run.

    Attributes:
        events: Every normalized event received, in arrival order.
        final_state: Terminal state name (``task_completed``, the two no-task states, a task
            failure name, or ``incomplete``).
        decisions: Decisions returned by the provider, in order.
        context_id: A2A context id of the conversation, when observed.
        task_id: Task id of the created task, when one was created.
        report: Last report artifact payload/text of a completed task, when observed.
        reports: Report artifact payloads in arrival order (a two-phase run has a baseline report
            and the modified report).
        error: Operator-facing reason of a terminal state that is not a task outcome.
    """

    events: list[dict[str, object]] = field(default_factory=list)
    final_state: str = FINAL_STATE_INCOMPLETE
    decisions: list[NegotiationDecision] = field(default_factory=list)
    context_id: str | None = None
    task_id: str | None = None
    report: dict[str, object] | None = None
    reports: list[dict[str, object]] = field(default_factory=list)
    error: str | None = None


