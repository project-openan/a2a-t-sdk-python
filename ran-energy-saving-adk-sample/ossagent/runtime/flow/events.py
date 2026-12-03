"""Event helpers of the A2A client flow."""


import logging
import math
from collections.abc import Mapping

from a2a.types import (
    StreamResponse,
    TaskState,
)
from a2a_t.core.metadata import (
    NEGOTIATION_CONTEXT_METADATA_KEY,
    MetadataContent,
    NegotiationContext,
    NegotiationPerformative,
)
from google.protobuf.json_format import ParseDict
from protocol.messages import (
    is_negotiation_message,
    metadata_to_dict,
    normalize_negotiation_metadata,
    parse_negotiation_context,
)
from shared.sse_event_consumer import (
    normalize_event,
    stream_response_payload,
)

from ossagent.runtime.flow.constants import _TERMINAL_STATE_NAMES
from ossagent.runtime.flow.models import ClientFlowError
from ossagent.runtime.flow.vendor_frames import (
    _DEFAULT_INFERRED_MAX_ROUNDS,
    _VENDOR_PERFORMATIVE_PATTERN,
    _response_metadata_mapping,
    _vendor_blocks,
    _VendorFrame,
)

_LOGGER = logging.getLogger("ran_energy_saving.client_flow")

def is_terminal_event(event: Mapping[str, object]) -> bool:
    """Report whether one normalized event is a terminal Task state."""
    return event.get("kind") == "status" and event.get("state") in _TERMINAL_STATE_NAMES


def is_stop_event(event: Mapping[str, object]) -> bool:
    """Report whether one normalized event ends a send phase (message or terminal state)."""
    return event.get("kind") == "message" or is_terminal_event(event)


def normalize_webhook_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Convert one webhook push JSON body into the normalized event shape.

    The receiver hands over the ``MessageToDict`` of a ``StreamResponse``; parsing it back into the
    protobuf type keeps the SSE and webhook paths on exactly one normalization implementation.
    """
    try:
        stream_response = StreamResponse()
        ParseDict(stream_response_payload(payload), stream_response)
        event = normalize_event(stream_response)
        # Keep the pushed frame itself for the On-the-wire panel; normalization intentionally
        # drops fields the flow does not read.
        event["wireBody"] = dict(payload)
        return event
    except Exception as exc:
        raise ClientFlowError(f"Unsupported webhook payload: {exc}") from exc



# ----------------------------------------------------------------------
# Event helpers
# ----------------------------------------------------------------------


def _request_with_context(user_request: str, conversation_context: str | None) -> str:
    """Prepend a delimited recent-turn block to the natural-language request."""
    if not conversation_context or not conversation_context.strip():
        return user_request
    return (
        "Conversation context (earlier turns of this client conversation):\n"
        f"{conversation_context.strip()}\n\n"
        "Current request:\n"
        f"{user_request}"
    )


def _set_current_task_t(provider: object, task_t: str) -> None:
    """Hand the dispatched Task-T to the decision provider when it exposes the hook.

    The provider may be a test double or the pure-A2A answer; only the ADK decision provider uses
    this. A run whose provider has no hook keeps the historical prompt.
    """
    setter = getattr(provider, "set_current_task_t", None)
    if callable(setter):
        setter(task_t)


def _require_prompt_text(content: MetadataContent, what: str) -> str:
    """Return the rendered prompt text of generated content, raising when it is missing."""
    text = content.prompt_text
    if not isinstance(text, str) or not text.strip():
        raise ClientFlowError(f"The SDK did not generate {what}.")
    return text


def _string_field(event: Mapping[str, object], key: str) -> str | None:
    """Return one string field of a normalized event, ``None`` when absent or not a string."""
    value = event.get(key)
    return value if isinstance(value, str) and value else None


def _task_id_of(events: list[dict[str, object]]) -> str | None:
    """Return the last task id carried by a batch of normalized events."""
    for event in reversed(events):
        task_id = _string_field(event, "task_id")
        if task_id:
            return task_id
    return None


def _task_id_of(events: list[dict[str, object]]) -> str | None:
    """Return the first Task id carried by a batch of normalized events."""
    for event in events:
        task_id = _string_field(event, "task_id")
        if task_id:
            return task_id
    return None


def _context_id_of(events: list[dict[str, object]]) -> str | None:
    """Return the first context id carried by a batch of normalized events."""
    for event in events:
        context_id = _string_field(event, "context_id")
        if context_id:
            return context_id
        metadata = event.get("metadata")
        if isinstance(metadata, Mapping):
            session = parse_negotiation_context(metadata)
            if session is not None:
                return session.id
    return None


def _vendor_performative(value: object) -> NegotiationPerformative | None:
    """Parse a wire performative case-insensitively."""
    if not isinstance(value, str):
        return None
    return NegotiationPerformative.try_parse(value.strip().upper())


def _vendor_identity(value: object) -> str | None:
    """Return the vendor's negotiation id as the exact string its reply must echo.

    A model may emit a numeric id, and a protobuf ``Struct`` returns numbers as floats; both are
    the vendor's handle, so they are coerced the same way the strict parser always did instead of
    being replaced by the A2A context id. A non-finite number, a container or bytes is not a handle
    and must not shadow a later usable id.
    """
    if isinstance(value, str):
        text = value
    elif isinstance(value, int) and not isinstance(value, bool):
        text = str(value)
    elif isinstance(value, float) and math.isfinite(value):
        text = str(value)
    else:
        return None
    return text if text.strip() else None


def _positive_round(value: object) -> int | None:
    """Return a positive round/maxRounds number from an int, float or numeric string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value >= 1 else None
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return int(number) if number.is_integer() and number >= 1 else None
    return None


def _frame_performative(frame: _VendorFrame) -> NegotiationPerformative | None:
    """Return the typed performative inside the decoded body, if any.

    A readable document is read block by block. The raw-string scan only remains for a body that
    did not decode at all (truncated JSON); it must never run over a rejected example envelope.
    """
    for document in frame.documents:
        for block in _vendor_blocks(document):
            for container in (block, _response_metadata_mapping(block)):
                if not isinstance(container, Mapping):
                    continue
                performative = _vendor_performative(container.get("performative"))
                if performative is not None:
                    return performative
    if frame.documents or "decode.embeddedRejected" in frame.rules:
        return None
    if isinstance(frame.raw, str):
        match = _VENDOR_PERFORMATIVE_PATTERN.search(frame.raw)
        if match is not None:
            return _vendor_performative(match.group(1))
    return None


def _vendor_negotiation_session(
    metadata: Mapping[str, object],
    frame: _VendorFrame,
    *,
    round_number: int,
    fallback_id: str,
) -> tuple[NegotiationContext | None, tuple[str, ...]]:
    """Build a session from every usable field of a possibly damaged ``negotiationContext``.

    Each field is salvaged independently: a malformed round no longer discards the vendor's
    negotiation id (the reply must echo it), and a lower-case performative no longer turns an
    abort into a proposal. The caller's counted round and the default budget cover the fields the
    vendor left out.
    """
    if not isinstance(metadata, Mapping) or (frame.raw is None and not frame.contexts):
        return None, ()
    rules: list[str] = []
    outer_present = metadata.get(NEGOTIATION_CONTEXT_METADATA_KEY) is not None
    if outer_present:
        if parse_negotiation_context(metadata) is None:
            rules.append("context.salvaged")
    else:
        rules.append("context.nested" if frame.contexts else "context.inferred")
    negotiation_id: str | None = None
    performative: NegotiationPerformative | None = None
    round_value: int | None = None
    max_rounds: int | None = None
    for context in frame.contexts:
        if negotiation_id is None:
            negotiation_id = _vendor_identity(context.get("id"))
        if performative is None:
            performative = _vendor_performative(context.get("performative"))
        if round_value is None:
            round_value = _positive_round(context.get("round"))
        if max_rounds is None:
            max_rounds = _positive_round(context.get("maxRounds"))
    if performative is None:
        performative = _frame_performative(frame)
    if performative is None:
        if frame.raw is None:
            # No body and no performative is not a proposal; keep the baseline session error
            # instead of asking for a decision on an empty body.
            return None, tuple(dict.fromkeys(rules))
        performative = NegotiationPerformative.PROPOSE
    if not outer_present:
        _LOGGER.warning(
            "the negotiation frame carries no usable negotiationContext; inferring "
            "performative=%s round=%s id=%s",
            performative.value,
            round_value or round_number,
            negotiation_id or fallback_id,
        )
    return (
        NegotiationContext(
            id=negotiation_id or fallback_id,
            round=round_value or max(round_number, 1),
            max_rounds=max_rounds or _DEFAULT_INFERRED_MAX_ROUNDS,
            performative=performative,
        ),
        tuple(dict.fromkeys(rules)),
    )


def _find_negotiation_message(
    events: list[dict[str, object]],
) -> tuple[dict[str, object], dict[str, object]] | None:
    """Return the last inbound Negotiation-T proposal of a batch and its metadata.

    A conformant A2A-T server sends the proposal as a standalone ``Message``. The vendor EMS
    instead delivers it inside ``statusUpdate.status.message``, which normalization keeps as a
    ``status`` event; only ``INPUT_REQUIRED`` hands the turn back to the client, so any other
    state that carries the same metadata is an observation, not a proposal to answer.
    """
    input_required = TaskState.Name(TaskState.TASK_STATE_INPUT_REQUIRED)
    for event in reversed(events):
        metadata = event.get("metadata")
        if not isinstance(metadata, Mapping):
            continue
        # The vendor writes the short ``Negotiation-T`` key; normalize it so every consumer below
        # sees the canonical extension URI.
        metadata_dict = normalize_negotiation_metadata(metadata_to_dict(metadata))
        if not is_negotiation_message(metadata_dict):
            continue
        kind = event.get("kind")
        if kind == "message":
            return event, metadata_dict
        if kind == "status" and event.get("state") == input_required:
            return event, metadata_dict
    return None
