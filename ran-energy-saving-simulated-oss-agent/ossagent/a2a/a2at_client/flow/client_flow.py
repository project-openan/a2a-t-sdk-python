"""A2A client flow of the RAN energy-saving sample (SSE and webhook, multi-round negotiation).

The flow owns the protocol correctness of the client side:

* it generates the initial Task-T prompt with the SDK ``fromText`` API and sends it as one A2A
  ``Message`` (the text part is the short request label; the prompt travels under ``Task-T/v1``);
* it consumes the response events — the SSE stream or the webhook pushes plus the non-blocking RPC
  reply — through one normalized event shape;
* whenever the server sends a pre-task ``Propose``, it asks the configured
  :class:`~ossagent.negotiation.adapters.NegotiationDecisionProvider` for a decision and renders the
  matching protocol message with the SDK ``fromText`` generators;
* an ``accept`` refills the Task-T prompt with ``fromDataWithSchema`` and, on a target or
  feasibility negotiation, carries the corrected value in its accept content; ``reject`` /
  ``abort`` are terminal. A2A-T has no counter performative: a sample-level ``counter`` decision is
  converted to an accept (target/feasibility) or a reject (information) before it is sent;
* the server owns round counting: the client always uses ``session.with_performative(...)`` and
  never calls ``next_round()``.

A negotiation ends on a plain end ``Message`` (``END_MESSAGE_TEXT``), a server ``Abort`` message,
or a terminal Task state. Reject and abort never create a Task.

The implementation lives in :mod:`ossagent.a2a.a2at_client.flow`; this module keeps the historical import
surface unchanged.
"""

from __future__ import annotations

from data_model.run_constants import FINAL_STATE_INCOMPLETE, FINAL_STATE_TASK_FAILED
from data_model.stream_events import is_stop_event, is_terminal_event
from infra.tracing.propagation import current_traceparent as current_traceparent

from ossagent.a2a.a2at_client.flow import flow as _flow_module
from ossagent.a2a.a2at_client.flow import requests as _requests
from ossagent.a2a.a2at_client.protocol import vendor_negotiation as _vendor_negotiation
from ossagent.a2a.a2at_client.protocol.constants import (
    DEFAULT_CALL_TIMEOUT_SECONDS,
    TASK_REQUEST_LABEL,
)
from ossagent.a2a.a2at_client.flow.events import normalize_webhook_payload
from ossagent.a2a.a2at_client.flow.flow import run_client_flow
from ossagent.a2a.a2at_client.flow.models import (
    ClientFlowError,
    ClientFlowResult,
    ClientTransport,
    CorrectionProvider,
    CorrectionRequest,
    DecisionMadeCallback,
    scripted_correction,
)
from ossagent.a2a.a2at_client.flow.transports import SseClientTransport, WebhookClientTransport

# Historical private helpers imported directly by the client-flow tests and the runtime.
_sdk_traceparent = _flow_module._sdk_traceparent
_call_context = _requests._call_context
_match_area_option = _requests._match_area_option
_merge_operator_answer = _requests._merge_operator_answer
_final_state = _vendor_negotiation._final_state

__all__ = [
    "DEFAULT_CALL_TIMEOUT_SECONDS",
    "FINAL_STATE_INCOMPLETE",
    "FINAL_STATE_TASK_FAILED",
    "TASK_REQUEST_LABEL",
    "ClientFlowError",
    "ClientFlowResult",
    "ClientTransport",
    "CorrectionProvider",
    "CorrectionRequest",
    "DecisionMadeCallback",
    "SseClientTransport",
    "WebhookClientTransport",
    "is_stop_event",
    "is_terminal_event",
    "normalize_webhook_payload",
    "run_client_flow",
    "scripted_correction",
]
