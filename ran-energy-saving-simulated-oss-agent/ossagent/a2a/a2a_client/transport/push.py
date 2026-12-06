"""Webhook transport of the vendor EMS client flow."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Final

from a2a.client.client import ClientCallContext
from a2a.types import SendMessageRequest, TaskPushNotificationConfig
from google.protobuf.json_format import MessageToDict
from data_model.messages import metadata_to_dict
from infra.config import DEFAULT_EMS_IDLE_TIMEOUT_SECONDS
from data_model.run_constants import PROTOCOL_A2A_T, PROTOCOL_PURE
from infra.tracing.trace import is_report_artifact

from data_model.stream_events import is_stop_event
from ossagent.a2a.a2a_client.transport.errors import (
    STREAM_CONFLICT_RETRY_DELAYS,
    EmsProtocolError,
    is_stream_conflict,
)
from ossagent.a2a.a2a_client.transport.helpers import (
    _frame_to_event,
    _is_input_required,
    _is_negotiation_event,
    _is_negotiation_metadata,
    _negotiation_performative,
    _optional_str,
    _reply_event,
)

if TYPE_CHECKING:
    from ossagent.a2a.a2a_client.client import EmsClient

_LOGGER = logging.getLogger("ran_energy_saving.ems_client")

#: Status that proves a sent answer was consumed: the change is applied and the Task keeps
#: running, so no further negotiation question is pending.
_WORKING_STATE: Final[str] = "TASK_STATE_WORKING"


def _is_task_working(event: Mapping[str, object]) -> bool:
    """Return whether one event reports the Task as accepted and executing."""
    return event.get("kind") == "status" and event.get("state") == _WORKING_STATE


class EmsWebhookTransport:
    """Client-flow transport for the vendor's non-streaming ``message:send`` + webhook mode.

    The real EMS is addressed with ``POST <base>/message:send``; task progress arrives through the
    embedded webhook receiver. The initial reply is inspected first because a negotiation message
    may be returned synchronously; pushed events are then consumed until a terminal state, a
    negotiation message or the idle backstop.
    """

    def __init__(
        self,
        client: EmsClient,
        *,
        queue: asyncio.Queue[dict[str, object]],
        push_url: str,
        push_token: str,
        push_auth_credentials: str = "",
        protocol: str = PROTOCOL_A2A_T,
        idle_timeout: float = DEFAULT_EMS_IDLE_TIMEOUT_SECONDS,
        bind: Callable[[str | None, str | None], None] | None = None,
        context_id: str = "",
        register_push_config: bool = True,
        retry_delays: tuple[float, ...] = STREAM_CONFLICT_RETRY_DELAYS,
        attached: asyncio.Event | None = None,
        on_task_bound: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        """Create one webhook transport.

        Args:
            client: raw EMS client.
            queue: queue fed by the webhook router for this run only.
            push_url: callback URL registered inline on every request.
            push_token: push token registered inline; the vendor ignores it.
            push_auth_credentials: ``user:password`` registered as the push Basic auth. The vendor
                rejects a push config without ``id`` or ``authentication`` with 500 INTERNAL.
            protocol: interaction protocol; only ``a2a-t`` sends extension headers.
            idle_timeout: backstop when no push arrives.
            bind: optional callback binding ``(task_id, context_id)`` to this run's queue. The
                vendor ignores the push token, so task/context identity is the only way to route
                its pushes on a process-level receiver.
            context_id: optional client-assigned A2A context id stamped on the first message, so
                every pushed event is routable from its ``contextId`` before a Task reply arrives.
            register_push_config: whether a message that names no Task registers the webhook
                inline. A follow-up that answers a vendor question keeps the registration made by
                the original request; registering again is rejected by the real EMS.
            retry_delays: backoff schedule for a transient ``TASK_STREAM_CONFLICT``; tests pass an
                empty tuple to keep the retry immediate.
            attached: caller-attachment lease. When it is still unset, the phase waits for the
                next push without an idle deadline: the A2A client's stream is open, so the caller
                must see the vendor's question on that stream instead of a background handoff. The
                lease is set by the request handler when the caller disconnects.
            on_task_bound: called with ``(task_id, context_id)`` as soon as the vendor identity is
                known, so the outer↔downstream binding is durable before a long wait.
        """
        self._retry_delays = retry_delays
        self._client = client
        self._queue = queue
        self._push_url = push_url
        self._push_token = push_token
        self._push_auth_credentials = push_auth_credentials
        self._protocol = protocol
        self._idle_timeout = idle_timeout
        self._bind = bind
        self._context_id = context_id
        self._register_push_config = register_push_config
        self._attached = attached
        self._on_task_bound = on_task_bound
        self._event_sink: Any | None = None
        #: Status message ids already returned by a synchronous reply or consumed from a push.
        #: The EMS reports every status on both channels with one id, and its webhook retry sender
        #: may deliver it more than once; the phase-level dedupe lives here so every protocol and
        #: every round of the same run shares it.
        self._seen_message_ids: set[str] = set()

    def set_event_sink(self, event_sink: Any | None) -> None:
        """Attach the live event sink used by ``run_client_flow``."""
        self._event_sink = event_sink

    def _emit(self, event: dict[str, object]) -> None:
        """Forward one normalized event to the attached sink, when any."""
        if self._event_sink is not None:
            self._event_sink(event)

    def _remember_message(self, event: Mapping[str, object]) -> bool:
        """Record one inbound status message id; ``True`` when it was already seen.

        Only a push is dropped on a repeat. The synchronous reply of the current send is the
        authoritative answer to that request even when the same status was observed earlier, so a
        repeated id there must not swallow the phase's only event.
        """
        message_id = _optional_str(event.get("message_id"))
        if not message_id:
            return False
        if message_id in self._seen_message_ids:
            return True
        self._seen_message_ids.add(message_id)
        return False

    def _bind_context(self, request: SendMessageRequest) -> None:
        """Stamp and bind the run's A2A context before the request leaves the process.

        A Modify send already names the Task it continues, so the Task identity is handed over to
        this run before the HTTP call: a push that beats the reply is routable from the send on,
        without a window where only the previous run ever owned the Task.
        """
        if not self._context_id:
            return
        if not request.message.context_id:
            request.message.context_id = self._context_id
        if self._bind is not None:
            self._bind(_optional_str(request.message.task_id), request.message.context_id)

    async def send(
        self,
        request: SendMessageRequest,
        call_context: ClientCallContext,
    ) -> list[dict[str, object]]:
        """Send one non-streaming message, register the webhook, and collect its events."""
        self._bind_context(request)
        # Only the send that creates the Task asks for a non-blocking reply: the webhook contract
        # depends on it. A Modify (``task_id`` set) continues a Task that already exists, and a
        # Negotiation-T reply names no Task at all, so there is nothing to return immediately —
        # the vendor asks for those two to carry no ``returnImmediately`` (their own modify and
        # negotiation sample messages carry no ``configuration`` at all).
        if not request.message.task_id and not _is_negotiation_metadata(
            metadata_to_dict(request.message.metadata)
        ):
            request.configuration.return_immediately = True
        if (
            not request.message.task_id
            and self._register_push_config
            and not _is_negotiation_metadata(metadata_to_dict(request.message.metadata))
        ):
            # Register the webhook only on the message that creates the Task. A Modify send
            # continues an existing Task whose registration is still in force, and the vendor
            # answers a second registration for that Task with "config already exists". A
            # Negotiation-T reply creates nothing: the vendor rejects a push configuration on it,
            # even when the reply carries no task id.
            config = TaskPushNotificationConfig(id=str(uuid.uuid4()), url=self._push_url)
            if self._push_auth_credentials:
                # The vendor uses Basic authentication for the callback. Sending the SDK token as
                # well is noise the EMS may ignore (or reject); keep the two modes exclusive.
                config.authentication.scheme = "Basic"
                config.authentication.credentials = self._push_auth_credentials
            elif self._push_token:
                config.token = self._push_token
            request.configuration.task_push_notification_config.CopyFrom(config)
        extension_header = ""
        if self._protocol == PROTOCOL_A2A_T:
            extension_header = str(call_context.service_parameters.get("A2A-Extensions", "") or "")
        payload = MessageToDict(request)
        performative = _negotiation_performative(payload)
        response_mode = performative is not None
        # A Task-T create opens a conversation; everything that continues one (a negotiation
        # answer, a Modify of an existing Task, a pure follow-up) may be answered with the Task's
        # next state, which ends this observation window.
        follow_up = response_mode or bool(request.message.task_id)
        reply = await self._send_with_stream_conflict_retry(payload, extension_header)
        events: list[dict[str, object]] = []
        reply_event = _reply_event(reply)
        # The vendor also pushes this same status; remember the reply's id before waiting so the
        # queued twin is recognised regardless of which channel arrives first.
        self._remember_message(reply_event)
        events.append(reply_event)
        self._emit(reply_event)
        task_id = _optional_str(reply_event.get("task_id"))
        event_context_id = _optional_str(reply_event.get("context_id"))
        if self._bind is not None:
            # The vendor ignores the push token, so the task/context identity is the only way to
            # tell this run's pushes from another concurrent run's on the shared callback port.
            self._bind(task_id, event_context_id)
        if self._on_task_bound is not None and task_id:
            # Persist the outer↔downstream identity before a potentially hours-long wait: a
            # process restart adopts the Task from it.
            await self._on_task_bound(task_id, event_context_id or "")
        if self._protocol == PROTOCOL_PURE and _is_input_required(reply_event):
            return events
        if _is_negotiation_event(reply_event):
            # A synchronous negotiation reply is the whole response for an initial send. For a
            # negotiation response, the vendor may push the next proposal on the same webhook, so
            # keep waiting like the SSE response path.
            if not response_mode:
                return events
        elif is_stop_event(reply_event):
            return events
        elif follow_up and _is_task_working(reply_event):
            # The answer was consumed: the vendor applied the accepted target and the Task is
            # executing. A further round would be an INPUT_REQUIRED question, not a WORKING
            # status, so waiting for the silence budget here only delays the handover.
            _LOGGER.info(
                "EMS webhook phase ends on %s after a follow-up; returning the events received",
                _WORKING_STATE,
            )
            return events
        # A process-owned run manager keeps polling the Task itself, so it does not need to
        # hold this callback quiet for the whole HTTP budget; it takes over after the shorter
        # silence window. Without a tracker the phase keeps the original idle backstop.
        budget = (
            self._client.config.poll_after_silence
            if self._client.config.defer_to_tracker and task_id
            else self._idle_timeout
        )
        # One budget per phase, counted from the reply: a vendor that keeps pushing (every 15 s
        # forever) must not restart the clock, or the phase and its caller never end. While the
        # caller's A2A stream is still attached there is no deadline at all: the caller is reading
        # this phase and must receive the vendor's next question on its own stream.
        deadline = asyncio.get_running_loop().time() + budget
        _LOGGER.info(
            "EMS webhook phase waiting: reply_state=%s task_id=%s budget=%.0fs live_sink=%s",
            reply_event.get("state") or "-",
            task_id or "-",
            budget,
            self._event_sink is not None,
        )
        while True:
            pushed: dict[str, object]
            if self._attached is not None and not self._attached.is_set():
                pushed_or_none = await self._wait_attached()
                if pushed_or_none is None:
                    # The caller disconnected: return what we have and let the tracker keep
                    # observing the Task.
                    _LOGGER.info("caller detached; returning the events received so far")
                    return events
                pushed = pushed_or_none
            else:
                remaining = max(deadline - asyncio.get_running_loop().time(), 0.0)
                try:
                    pushed = await asyncio.wait_for(self._queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    _LOGGER.info(
                        "EMS webhook phase idle for %.0fs; returning the events received%s",
                        budget,
                        " (handing the task to background tracking)" if budget != self._idle_timeout else "",
                    )
                    return events
            event = _frame_to_event(pushed)
            duplicate = self._remember_message(event)
            # Record the frame even when the flow ignores it: wire.jsonl is evidence, and a
            # dropped duplicate must stay visible (with its reason) rather than disappear.
            recorder = getattr(self._client, "record_inbound", None)
            if callable(recorder):
                recorder(pushed, source="webhook", dropped="duplicate" if duplicate else "")
            if duplicate:
                _LOGGER.info(
                    "ignoring a duplicate webhook push: message_id=%s state=%s",
                    event.get("message_id"),
                    event.get("state"),
                )
                continue
            events.append(event)
            self._emit(event)
            task_id = _optional_str(event.get("task_id")) or task_id
            if self._protocol == PROTOCOL_PURE and _is_input_required(event):
                return events
            if is_stop_event(event) or is_report_artifact(event) or _is_negotiation_event(event):
                return events
            if follow_up and _is_task_working(event):
                # The vendor applied our answer; the next event, if any, is the Task's progress,
                # and a further question would arrive as INPUT_REQUIRED.
                _LOGGER.info(
                    "EMS webhook phase ends on %s after a follow-up; returning the events received",
                    _WORKING_STATE,
                )
                return events

    async def _wait_attached(self) -> dict[str, object] | None:
        """Wait for the next push while the caller is attached; ``None`` when it disconnects.

        No idle deadline applies here: the caller's A2A stream owns the phase, and the A2A client
        stops its stream at ``INPUT_REQUIRED``, so a question reaches the page directly instead of
        a background handoff.
        """
        assert self._attached is not None
        push_task = asyncio.create_task(self._queue.get())
        detach_task = asyncio.create_task(self._attached.wait())
        try:
            done, _ = await asyncio.wait(
                {push_task, detach_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (push_task, detach_task):
                if not task.done():
                    task.cancel()
        if push_task in done:
            return push_task.result()
        return None

    async def _send_with_stream_conflict_retry(
        self,
        payload: Mapping[str, object],
        extension_header: str,
    ) -> dict[str, object]:
        """Send once, retrying the vendor's transient per-Task stream conflict.

        The vendor answers a follow-up while it still considers the Task stream active with HTTP
        409 ``TASK_STREAM_CONFLICT``. The webhook path owns no stream to close, so the client waits
        briefly and retries the same message; the message id is unchanged, so a vendor that
        deduplicates does not apply the answer twice.
        """
        attempt = 0
        while True:
            try:
                return await self._client.send_message(payload, extension_header=extension_header)
            except EmsProtocolError as exc:
                if attempt >= len(self._retry_delays) or not is_stream_conflict(exc):
                    raise
                delay = self._retry_delays[attempt]
                attempt += 1
                _LOGGER.warning(
                    "EMS task stream busy (TASK_STREAM_CONFLICT); retrying in %.0fs (attempt %d/%d)",
                    delay,
                    attempt,
                    len(self._retry_delays),
                )
                await asyncio.sleep(delay)

    async def cancel(self, task_id: str, call_context: ClientCallContext | None = None) -> None:
        """Cancel one Task; the known HTTP 503 is not an error."""
        del call_context
        await self._client.cancel_task(task_id)


