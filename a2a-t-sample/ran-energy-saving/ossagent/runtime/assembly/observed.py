"""SDK-observed transport wrapper."""

from __future__ import annotations

import logging
from typing import Any

from a2a.client.client import ClientCallContext
from shared.config import (
    SampleConfig,
)
from shared.sdk_observability import (
    sdk_observability_config,
)

from ossagent.runtime.client_flow import (
    ClientTransport,
)

_LOGGER = logging.getLogger("ran_energy_saving.client_runtime")

class _SdkObservedTransport:
    """Wrap one EMS transport: a SDK CLIENT span per ``send`` in ``both`` mode.

    The vendor EMS path never builds an a2a-sdk client, so the transport decorator cannot reach
    it. ``a2at_client_call`` gives every send the same protocol span as the a2a-sdk decorator and
    joins the sample run trace through the traceparent seeded in ``headers``.
    """

    def __init__(self, transport: ClientTransport, *, config: SampleConfig, operation: str) -> None:
        self._transport = transport
        self._config = config
        self._operation = operation

    def __getattr__(self, name: str) -> Any:
        """Delegate capabilities this decorator does not override.

        ``set_event_sink`` matters: without it the client flow cannot attach its live observer,
        so the run sees every event only after ``send`` returns -- a 120 s webhook phase then
        hides the vendor's ``WORKING`` acceptance from the page and the tester until it is over.
        """
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._transport, name)

    async def send(self, request: Any, call_context: ClientCallContext) -> list[dict[str, object]]:
        """Send one message inside one SDK CLIENT span."""
        from a2a_t.observability import a2at_client_call
        from protocol.messages import metadata_to_dict
        from shared.sdk_observability import sample_attributes
        from shared.trace_propagation import (
            current_traceparent,
            current_vendor_traceparent,
            reset_vendor_traceparent,
            set_vendor_traceparent,
        )

        message = request.message
        traceparent = current_traceparent()
        # Temporary debug: the parent the SDK CLIENT span will hang under, before the SDK
        # overwrites the header with its own span id.
        _LOGGER.info("outgoing parent traceparent: %s", traceparent or "<empty>")
        headers: dict[str, str] = {"traceparent": traceparent} if traceparent else {}
        with a2at_client_call(
            self._operation,
            headers=headers,
            task_id=str(message.task_id or "") or None,
            context_id=str(message.context_id or "") or None,
            message_id=str(getattr(message, "message_id", "") or "") or None,
            message_metadata=metadata_to_dict(message.metadata),
            attributes=sample_attributes(),
            config=sdk_observability_config(self._config),
        ) as call:
            # The vendor must join the SDK CLIENT span (so the peer's SERVER span nests under
            # it), not the sample's business span. Bind the injected traceparent for this send
            # only; token / task calls keep naming their own span.
            token = (
                set_vendor_traceparent(str(call.headers.get("traceparent", "")))
                if call.span is not None
                else None
            )
            # Temporary debug of the SDK span / vendor-context join. Remove after the
            # langfuse attachment is diagnosed.
            _LOGGER.info(
                "sdk client call: span=%s traceparent=%s",
                call.span is not None,
                str(call.headers.get("traceparent", "")) or "<empty>",
            )
            _LOGGER.info(
                "vendor traceparent after set: %s",
                current_vendor_traceparent() or "<empty>",
            )
            try:
                return await self._transport.send(request, call_context)
            finally:
                if token is not None:
                    reset_vendor_traceparent(token)


