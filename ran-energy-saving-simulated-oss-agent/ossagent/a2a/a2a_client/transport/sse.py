"""SSE transport of the vendor EMS client flow."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from a2a.client.client import ClientCallContext
from a2a.types import SendMessageRequest
from google.protobuf.json_format import MessageToDict
from data_model.run_constants import PROTOCOL_A2A_T, PROTOCOL_PURE
from infra.tracing.trace import PHASE_NEGOTIATION

from data_model.stream_events import is_stop_event, is_terminal_event
from ossagent.a2a.a2a_client.transport.errors import (
    EmsNegotiationRequiredError,
    EmsTimeoutError,
)
from ossagent.a2a.a2a_client.transport.helpers import (
    _context_id,
    _ems_span,
    _frame_to_event,
    _is_input_required,
    _is_negotiation_metadata,
    _is_negotiation_response,
    _message_text,
)

if TYPE_CHECKING:
    from ossagent.a2a.a2a_client.client import EmsClient

_LOGGER = logging.getLogger("ran_energy_saving.ems_client")


class EmsSseTransport:
    """Existing client-flow transport backed by :class:`EmsClient`.

    It converts raw JSON frames back into ``StreamResponse`` objects so
    :func:`data_model.stream_events.normalize_event` stays the single normalization point.
    """

    def __init__(
        self,
        client: EmsClient,
        *,
        protocol: str = PROTOCOL_A2A_T,
        request_timeout: float | None = None,
        read_after_send: bool | None = None,
    ) -> None:
        """Create one transport.

        Args:
            client: raw EMS client.
            protocol: interaction protocol; only ``a2a-t`` sends extension headers.
            request_timeout: terminal-poll budget; defaults to the client configuration.
            read_after_send: keep reading a negotiation-response stream for the next proposal;
                defaults to the client configuration.
        """
        self._client = client
        self._protocol = protocol
        self._request_timeout = client.config.request_timeout if request_timeout is None else request_timeout
        self._read_after_send = client.config.read_after_send if read_after_send is None else read_after_send
        self._event_sink: Any | None = None

    def set_event_sink(self, event_sink: Any | None) -> None:
        """Attach the live event sink used by ``run_client_flow``."""
        self._event_sink = event_sink

    def _emit(self, event: dict[str, object]) -> None:
        """Forward one normalized event to the attached sink, when any."""
        if self._event_sink is not None:
            self._event_sink(event)

    async def send(
        self,
        request: SendMessageRequest,
        call_context: ClientCallContext,
    ) -> list[dict[str, object]]:
        """Send one message and return the normalized events up to the first stop point.

        Raises:
            EmsNegotiationRequiredError: when the EMS returns a message without a Task.
            EmsProtocolError: on a malformed frame or an unexpected HTTP status.
        """
        payload = MessageToDict(request)
        extension_header = ""
        if self._protocol == PROTOCOL_A2A_T:
            extension_header = str(call_context.service_parameters.get("A2A-Extensions", "") or "")
        events: list[dict[str, object]] = []
        task_id: str | None = None
        # The vendor answers a negotiation response on a new stream; after ACCEPT the next
        # proposal carries a *new* negotiation id on the same context id. Returning at the first
        # structured message would drop it, so response sends keep reading until the stream idles
        # or reaches a terminal Task.
        read_after_send = self._read_after_send and _is_negotiation_response(payload)
        async for frame in self._client.stream_message(payload, extension_header=extension_header):
            if "message" in frame and task_id is None:
                message = frame.get("message")
                if isinstance(message, Mapping):
                    metadata = message.get("metadata")
                    if isinstance(metadata, Mapping) and _is_negotiation_metadata(metadata):
                        # A structured negotiation: let the existing flow read the
                        # Negotiation-T metadata and ask the decision provider.
                        event = _frame_to_event(frame)
                        events.append(event)
                        self._emit(event)
                        if not read_after_send:
                            return events
                        continue
                    if self._protocol == PROTOCOL_PURE:
                        # A pure request declares no Negotiation-T extension, so the vendor
                        # answers with a plain agent message. It is the turn boundary for the
                        # pure flow, exactly like the webhook transport already treats it.
                        event = _frame_to_event(frame)
                        events.append(event)
                        self._emit(event)
                        return events
                    context_id = _context_id(message)
                    text = _message_text(message)
                    self._client.record_error("EmsNegotiationRequiredError", text, frame)
                    _ems_span(
                        phase=PHASE_NEGOTIATION,
                        title="RAN side asked for more information",
                        title_key="emsNegotiation",
                        detail={"contextId": context_id, "text": text[:1000]},
                    )
                    raise EmsNegotiationRequiredError(context_id, text)
            if "task" in frame:
                task = frame.get("task")
                if isinstance(task, Mapping) and isinstance(task.get("id"), str):
                    task_id = task["id"]
            event = _frame_to_event(frame)
            if event.get("kind") == "raw":
                self._client.record_error("ParseError", "Unrecognized StreamResponse frame", frame)
            events.append(event)
            self._emit(event)
            if self._protocol == PROTOCOL_PURE and _is_input_required(event):
                # Pure A2A: INPUT_REQUIRED is the server's turn boundary; do not wait for a
                # terminal state that arrives only after the client answers.
                return events
            if is_stop_event(event):
                break
        has_negotiation = any(
            isinstance(event.get("metadata"), Mapping) and _is_negotiation_metadata(event["metadata"])
            for event in events
        )
        if (
            task_id is not None
            and not has_negotiation
            and not any(is_terminal_event(event) for event in events)
            and not self._client.config.defer_to_tracker
        ):
            try:
                task = await self._client.wait_for_terminal(task_id, timeout=self._request_timeout)
            except EmsTimeoutError:
                _LOGGER.warning(
                    "EMS task %s did not finish within %.0fs; returning the events received",
                    task_id,
                    self._request_timeout,
                )
            else:
                # The terminal comes from the poll fallback, not from a wire frame: it ends the
                # call for the caller but stays out of the event stream (trace / demo state).
                events.append(_frame_to_event({"task": task}))
        return events

    async def cancel(self, task_id: str, call_context: ClientCallContext | None = None) -> None:
        """Cancel one Task; the known HTTP 503 is not an error."""
        del call_context
        await self._client.cancel_task(task_id)


