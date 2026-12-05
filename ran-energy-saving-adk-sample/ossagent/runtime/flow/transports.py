"""Client transports of the A2A client flow."""


import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from typing import cast

from a2a.client.client import ClientCallContext
from a2a.types import (
    CancelTaskRequest,
    SendMessageRequest,
    StreamResponse,
    TaskPushNotificationConfig,
)
from shared.config import DEFAULT_WEBHOOK_IDLE_TIMEOUT
from shared.sse_event_consumer import (
    normalize_event,
    stream_response_body,
)
from shared.trace import (
    is_report_artifact,
)

from ossagent.runtime.flow.events import (
    _string_field,
    is_stop_event,
    normalize_webhook_payload,
)
from ossagent.runtime.flow.models import ClientFlowError, SendMessageClient

_LOGGER = logging.getLogger("ran_energy_saving.client_flow")

class SseClientTransport:
    """SSE transport: stream one ``message:send`` and stop at the first message/terminal event.

    The optional event sink is invoked for every normalized event as soon as the stream yields it,
    which lets the Web UI show a round while the flow is still waiting for the next one.
    """

    def __init__(self, client: SendMessageClient) -> None:
        """Create one SSE transport over an a2a-sdk client."""
        self._client = client
        self._event_sink: Callable[[dict[str, object]], None] | None = None

    def set_event_sink(self, event_sink: Callable[[dict[str, object]], None] | None) -> None:
        """Attach the live event sink used by :func:`run_client_flow`."""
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
        """Send one message and consume its stream until a stop point."""
        events: list[dict[str, object]] = []
        # The SDK declares an AsyncIterator but every implementation is an async generator; the
        # cast only makes its ``aclose`` visible to the type checker.
        stream = cast(AsyncGenerator[StreamResponse, None], self._client.send_message(request, context=call_context))
        # A stop event ends our observation, not the server stream: close it here so the HTTP
        # response and the SDK's own cleanup do not wait for garbage collection.
        async with aclosing(stream) as responses:
            async for stream_response in responses:
                event = normalize_event(stream_response)
                event["wireBody"] = stream_response_body(stream_response)
                events.append(event)
                self._emit(event)
                if is_stop_event(event):
                    break
        _LOGGER.debug("sse phase finished: events=%d", len(events))
        return events

    async def cancel(self, task_id: str, call_context: ClientCallContext | None = None) -> None:
        """Cancel the named Task (used when a two-phase run cannot send its Modify)."""
        await _cancel_task(self._client, task_id, call_context)


class WebhookClientTransport:
    """Webhook transport: non-blocking send with inline push registration.

    The RPC reply is inspected first because a pre-task negotiation message is never pushed; task
    events then arrive on the embedded receiver's queue. The idle timeout is the backstop that ends
    a phase when the server pushes nothing.
    """

    def __init__(
        self,
        client: SendMessageClient,
        *,
        queue: asyncio.Queue[dict[str, object]],
        push_url: str,
        push_token: str,
        push_auth_credentials: str = "",
        idle_timeout: float = float(DEFAULT_WEBHOOK_IDLE_TIMEOUT),
        bind: Callable[[str | None, str | None], None] | None = None,
        context_id: str = "",
    ) -> None:
        """Create one webhook transport.

        Args:
            client: a2a-sdk client whose ``send_message`` is an async generator.
            queue: Queue fed by the webhook router for this run only.
            push_url: Receiver callback URL registered inline on the send that creates the Task.
            push_token: Push token checked by the receiver; used only when no Basic credentials
                are configured.
            push_auth_credentials: ``user:password`` registered as ``Basic`` authentication. The
                vendor EMS authenticates its callback this way; configuring it makes the local hop
                exercise the same client path instead of the SDK push token.
            idle_timeout: Backstop timeout waiting for pushed events.
            bind: Optional callback binding ``(task_id, context_id)`` to this run's queue. The
                router uses it to demultiplex a process-level receiver; a push that arrives before
                the RPC reply is buffered and flushed when the bind lands.
            context_id: Optional client-assigned A2A context id. Setting it before the first send
                makes every pushed event routable from its ``contextId`` alone, even when the
                server answers with a bare message instead of a Task.
        """
        self._client = client
        self._queue = queue
        self._push_url = push_url
        self._push_token = push_token
        self._push_auth_credentials = push_auth_credentials
        self._idle_timeout = idle_timeout
        self._bind = bind
        self._context_id = context_id
        self._event_sink: Callable[[dict[str, object]], None] | None = None

    def set_event_sink(self, event_sink: Callable[[dict[str, object]], None] | None) -> None:
        """Attach the live event sink used by :func:`run_client_flow`."""
        self._event_sink = event_sink

    def _emit(self, event: dict[str, object]) -> None:
        """Forward one normalized event to the attached sink, when any."""
        if self._event_sink is not None:
            self._event_sink(event)

    def _bind_context(self, request: SendMessageRequest) -> None:
        """Stamp the run's A2A context on the message and bind it before the request leaves.

        The server echoes the context on every pushed event, so binding before the send removes
        the pre-reply window for the context-keyed subset. The task id is still bound from the
        reply, which is the stronger key for status/artifact events.
        """
        if not self._context_id:
            return
        if not request.message.context_id:
            request.message.context_id = self._context_id
        if self._bind is not None:
            self._bind(None, request.message.context_id)

    async def send(
        self,
        request: SendMessageRequest,
        call_context: ClientCallContext,
    ) -> list[dict[str, object]]:
        """Send one non-blocking message, register push inline, and collect its events."""
        self._bind_context(request)
        request.configuration.return_immediately = True
        # This transport serves our own server, where the Task is created when the negotiation is
        # accepted: the negotiation reply is the create send and must carry the registration. A
        # send that already names a Task is a continuation, and the mock now keeps one immutable
        # config per Task — re-registering there answers ``Config already exist``, exactly like the
        # vendor. The vendor's extra rule (no push config on a negotiation reply) stays in
        # ``EmsWebhookTransport``.
        if not request.message.task_id:
            config = TaskPushNotificationConfig(url=self._push_url)
            if self._push_auth_credentials:
                # The vendor authenticates its callback with Basic; sending the SDK token as well
                # is noise the EMS may reject. Keep the two modes exclusive, as the EMS transport
                # does.
                config.authentication.scheme = "Basic"
                config.authentication.credentials = self._push_auth_credentials
            elif self._push_token:
                config.token = self._push_token
            request.configuration.task_push_notification_config.CopyFrom(config)
        events: list[dict[str, object]] = []
        reply: StreamResponse | None = None
        loop = asyncio.get_running_loop()
        send_started = loop.time()
        stream = cast(AsyncGenerator[StreamResponse, None], self._client.send_message(request, context=call_context))
        async with aclosing(stream) as responses:
            async for stream_response in responses:
                reply = stream_response
        # The reply is the last event of the phase, so the backstop starts when it lands and the
        # send duration is not charged as silence. Without a reply the send itself is the only
        # reference point.
        phase_started = loop.time() if reply is not None else send_started
        if reply is not None:
            reply_event = normalize_event(reply)
            reply_event["wireBody"] = stream_response_body(reply)
            events.append(reply_event)
            self._emit(reply_event)
            if self._bind is not None:
                # The router can only route this run's pushes once it knows the identities the
                # server assigned to it; bind them before waiting on the shared receiver.
                self._bind(
                    _string_field(reply_event, "task_id"),
                    _string_field(reply_event, "context_id"),
                )
            if is_stop_event(reply_event):
                return events
        # One budget per phase, counted from the reply: a server that keeps pushing must not
        # restart the clock, or the phase (and the caller waiting on it) never ends.
        deadline = phase_started + self._idle_timeout
        while True:
            remaining = max(deadline - asyncio.get_running_loop().time(), 0.0)
            try:
                payload = await asyncio.wait_for(self._queue.get(), timeout=remaining)
            except TimeoutError:
                _LOGGER.info("webhook phase idle for %gs; treating it as complete", self._idle_timeout)
                return events
            event = normalize_webhook_payload(payload)
            events.append(event)
            self._emit(event)
            # The report artifact ends a webhook phase: the underlying energy-saving task is
            # long-running and stays WORKING after it (design §7.1 / old webhook parity). The ADK
            # executor also emits one artifact per tool call, so only the named/stamped report
            # artifact ends the phase; stopping at the first tool artifact would lose the report.
            if is_stop_event(event) or is_report_artifact(event):
                return events

    async def cancel(self, task_id: str, call_context: ClientCallContext | None = None) -> None:
        """Cancel the named Task (used when a two-phase run cannot send its Modify)."""
        await _cancel_task(self._client, task_id, call_context)


async def _cancel_task(
    client: SendMessageClient,
    task_id: str,
    call_context: ClientCallContext | None,
) -> None:
    """Cancel one Task through the SDK client, failing clearly when it cannot."""
    cancel_task = getattr(client, "cancel_task", None)
    if cancel_task is None:
        raise ClientFlowError("The A2A client does not support cancelling a Task.")
    await cancel_task(CancelTaskRequest(id=task_id), context=call_context)


