"""Frame decoding and shared value helpers of the vendor EMS client."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Final

import httpx
from a2a.types import StreamResponse
from a2a_t.core.metadata import (
    NEGOTIATION_CONTEXT_METADATA_KEY,
    NEGOTIATION_T_EXTENSION_URI,
)
from google.protobuf.json_format import ParseDict, ParseError
from shared.sse_event_consumer import normalize_event, stream_response_payload
from shared.trace import record_span

_LOGGER = logging.getLogger("ran_energy_saving.ems_client")

#: Sentinel meaning "this task did not select a run directory".
_WIRE_UNSET: Final[object] = object()

#: Task states that end a poll. The vendor spells cancellation with one ``L``.
EMS_TERMINAL_STATES: Final[frozenset[str]] = frozenset(
    {
        "TASK_STATE_COMPLETED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_FAILED",
        "TASK_STATE_REJECTED",
    }
)

#: Default request budget of one EMS call.
DEFAULT_EMS_CONNECT_TIMEOUT_SECONDS: Final[float] = 10.0

#: Upper bound of a stored request/response body excerpt in an error message.
_ERROR_EXCERPT_LENGTH: Final[int] = 500

#: Response headers kept when an EMS call fails. The vendor puts its quota diagnosis in
#: ``x-hiro-apigw-err-desc`` / ``x-tiered-rate-limit`` and its recovery hint in ``retry-after``;
#: the rest identify the exchange. Every other header is dropped before it reaches the wire log.
_FAILURE_HEADER_NAMES: Final[tuple[str, ...]] = (
    "date",
    "retry-after",
    "x-tiered-rate-limit",
    "x-hiro-apigw-err-desc",
    "content-type",
    "x-request-id",
)


def _reply_event(reply: Mapping[str, object]) -> dict[str, object]:
    """Normalize one ``message:send`` reply into the shared event shape."""
    raw = dict(reply)
    if "task" in reply or "message" in reply:
        event = _frame_to_event(reply)
    elif isinstance(reply.get("id"), str) and "status" in reply:
        event = _frame_to_event({"task": reply})
    elif isinstance(reply.get("messageId"), str):
        event = _frame_to_event({"message": reply})
    else:
        event = _frame_to_event(reply)
    # The reply the vendor sent, before templateSpecific shaping: this is the raw response the
    # On-the-wire panel must show.
    event["wireBody"] = raw
    return event


def _is_negotiation_event(event: Mapping[str, object]) -> bool:
    """Return whether one normalized event carries structured negotiation metadata."""
    metadata = event.get("metadata")
    return isinstance(metadata, Mapping) and _is_negotiation_metadata(metadata)


def _frame_to_event(frame: Mapping[str, object]) -> dict[str, object]:
    """Convert one raw JSON frame into the normalized event shape."""
    raw = dict(frame)
    try:
        response = StreamResponse()
        ParseDict(stream_response_payload(frame), response)
        event = normalize_event(response)
    except (ParseError, TypeError, ValueError):
        return {"kind": "raw", "frame": raw, "wireBody": raw}
    event["wireBody"] = raw
    return event


def _task_state(task: Mapping[str, object]) -> str:
    """Return the state name of one Task document."""
    status = task.get("status")
    if isinstance(status, Mapping):
        state = status.get("state")
        if isinstance(state, str):
            return state
    state = task.get("state")
    return state if isinstance(state, str) else ""


def _message_text(message: Mapping[str, object]) -> str:
    """Return the first text part of one Message JSON document."""
    parts = message.get("parts")
    if isinstance(parts, list) and parts:
        first = parts[0]
        if isinstance(first, Mapping) and isinstance(first.get("text"), str):
            return str(first["text"])
    return ""


def _context_id(message: Mapping[str, object]) -> str:
    """Return the context id of one Message JSON document."""
    for key in ("contextId", "context_id"):
        value = message.get(key)
        if isinstance(value, str):
            return value
    return ""


def _optional_str(value: object) -> str | None:
    """Return a stripped string value, ``None`` for a missing or non-string value."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _first_str(data: Mapping[str, object], *keys: str) -> str:
    """Return the first non-empty string value among ``keys``."""
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _positive_number(value: object, *, default: float) -> float:
    """Return a positive finite number, or ``default`` for a missing/invalid value."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _excerpt(text: str, limit: int = _ERROR_EXCERPT_LENGTH) -> str:
    """Return a short single-line excerpt of one response body."""
    compact = " ".join(text.split())
    if not compact:
        # The vendor answers a quota rejection with an empty body; an empty excerpt would make
        # the error read ``HTTP 429: `` and hide that the body was in fact empty.
        return "<empty body>"
    return compact[:limit] + ("..." if len(compact) > limit else "")


def _failure_headers(response: httpx.Response) -> dict[str, str]:
    """Return the whitelisted headers of one failed response (credentials are never included)."""
    return {name: response.headers[name] for name in _FAILURE_HEADER_NAMES if name in response.headers}


def _response_headers(response: httpx.Response) -> dict[str, str]:
    """Return every header of one successful response; :func:`redact` masks credentials."""
    return {name: value for name, value in response.headers.items()}


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Return the response's ``Retry-After`` in seconds, or ``None`` when absent or unusable.

    Only the delta-seconds form is parsed; an HTTP-date is ignored so a parsing mistake can never
    produce a huge or negative delay.
    """
    value = response.headers.get("retry-after", "").strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def _is_negotiation_metadata(metadata: Mapping[str, object]) -> bool:
    """Return whether one message metadata map carries a structured negotiation."""
    return NEGOTIATION_T_EXTENSION_URI in metadata or NEGOTIATION_CONTEXT_METADATA_KEY in metadata


def _is_input_required(event: Mapping[str, object]) -> bool:
    """Return whether one normalized event hands the turn back to the client (pure A2A)."""
    return event.get("state") == "TASK_STATE_INPUT_REQUIRED"


def _negotiation_performative(payload: Mapping[str, object]) -> str | None:
    """Return the outbound Negotiation-T performative, ``None`` when the payload is no response."""
    message = payload.get("message")
    if not isinstance(message, Mapping):
        return None
    metadata = message.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    context = metadata.get(NEGOTIATION_CONTEXT_METADATA_KEY)
    if not isinstance(context, Mapping):
        return None
    performative = context.get("performative")
    if not isinstance(performative, str):
        return None
    value = performative.upper()
    return value if value in {"ACCEPT", "PROPOSE", "REJECT", "ABORT"} else None


def _is_negotiation_response(payload: Mapping[str, object]) -> bool:
    """Return whether an outbound payload is a negotiation response (not the initial Task-T)."""
    return _negotiation_performative(payload) is not None


def _frame_error_message(frame: Mapping[str, object]) -> str:
    """Render the vendor's ``error`` envelope as one readable message."""
    error = frame.get("error")
    if isinstance(error, Mapping):
        code = error.get("code")
        message = str(error.get("message") or "").strip()
        status = str(error.get("status") or "").strip()
        parts = [part for part in (status, f"code={code}" if code is not None else "") if part]
        prefix = f"EMS error frame ({', '.join(parts)})" if parts else "EMS error frame"
        return f"{prefix}: {message or _excerpt(json.dumps(dict(frame), ensure_ascii=False))}"
    return f"EMS error frame: {_excerpt(json.dumps(dict(frame), ensure_ascii=False))}"


def _ems_span(
    *,
    phase: str,
    title: str,
    title_key: str,
    detail: Mapping[str, object] | None = None,
) -> None:
    """Emit one developer-evidence span of the raw EMS exchange.

    The kind is ``transport``, not ``tool``: these rows are wire evidence (token acquisition,
    stream opens, every poll), not model tool calls. Only the ``full`` trace level exports them,
    so a real-EMS long task does not add one ``tool`` observation per poll.
    """
    payload = dict(detail or {})
    payload["titleKey"] = title_key
    record_span(
        kind="transport",
        phase=phase,
        title=title,
        prefix="ems",
        actor="ems",
        side="client",
        detail=payload,
    )


def _is_hex(value: str, length: int) -> bool:
    """Return whether ``value`` is exactly ``length`` lowercase hex digits."""
    return len(value) == length and all(char in "0123456789abcdef" for char in value)
