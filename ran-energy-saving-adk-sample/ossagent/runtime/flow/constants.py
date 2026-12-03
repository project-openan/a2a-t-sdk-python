"""Constants of the A2A client flow."""


import logging
import re
from typing import Final

from a2a.types import (
    TaskState,
)
from a2a_t.core.standard_templates import (
    FEASIBILITY_NEGOTIATION_ACCEPT_REJECT_URI,
    FEASIBILITY_NEGOTIATION_PROPOSE_URI,
    INFORMATION_NEGOTIATION_ACCEPT_REJECT_URI,
    INFORMATION_NEGOTIATION_PROPOSE_URI,
    TARGET_NEGOTIATION_ACCEPT_REJECT_URI,
    TARGET_NEGOTIATION_PROPOSE_URI,
)
from protocol.negotiation_kind import (
    NegotiationKind,
)
from shared.config import DEFAULT_HTTP_TIMEOUT_SECONDS

_LOGGER = logging.getLogger("ran_energy_saving.client_flow")


#: Short label carried in the text part of every message (the protocol content lives in metadata).
TASK_REQUEST_LABEL: Final[str] = "create ran energy saving task"

#: Short label of the follow-up Task-T that modifies an existing Task.
TASK_MODIFY_LABEL: Final[str] = "modify ran energy saving task"

#: Final state when a terminal Task state other than COMPLETED is reached.
FINAL_STATE_TASK_REJECTED: Final[str] = "task_rejected"
FINAL_STATE_TASK_FAILED: Final[str] = "task_failed"

#: Final state when the event stream ends without a terminal event.
FINAL_STATE_INCOMPLETE: Final[str] = "incomplete"

#: Terminal Task states of the A2A SDK request handler.
_TERMINAL_STATE_NAMES: Final[frozenset[str]] = frozenset(
    TaskState.Name(state)
    for state in (
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_REJECTED,
    )
)

#: Default maximum number of client sends; a backstop against a server that never terminates.
DEFAULT_MAX_EXCHANGES: Final[int] = 16

#: Default HTTP budget of one A2A send; the client runtime passes the configured value. It reuses
#: the sample configuration default so the flow and the httpx client cannot drift.
DEFAULT_CALL_TIMEOUT_SECONDS: Final[float] = DEFAULT_HTTP_TIMEOUT_SECONDS

#: Negotiation-T accept/reject template URI per kind.
_ACCEPT_REJECT_TEMPLATE_URI_BY_KIND: Final[dict[str, str]] = {
    NegotiationKind.INFORMATION.value: INFORMATION_NEGOTIATION_ACCEPT_REJECT_URI,
    NegotiationKind.TARGET.value: TARGET_NEGOTIATION_ACCEPT_REJECT_URI,
    NegotiationKind.FEASIBILITY.value: FEASIBILITY_NEGOTIATION_ACCEPT_REJECT_URI,
}

#: Negotiation-T propose template URI per kind.
_PROPOSE_TEMPLATE_URI_BY_KIND: Final[dict[str, str]] = {
    NegotiationKind.INFORMATION.value: INFORMATION_NEGOTIATION_PROPOSE_URI,
    NegotiationKind.TARGET.value: TARGET_NEGOTIATION_PROPOSE_URI,
    NegotiationKind.FEASIBILITY.value: FEASIBILITY_NEGOTIATION_PROPOSE_URI,
}

#: Marker of the server's information-propose text that lists the missing parameter names.
_MISSING_ITEMS_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:missing items?|provide the following items?)\s*:\s*([^.]+)\.", re.IGNORECASE
)

# A Task-T throughput target is parsed by :mod:`protocol.target_grammar`. The flow used to own a
# tilde-only copy here, which silently dropped the hyphen/colon form the English slot overlay and
# the vendor Task-T actually carry.

#: Heading opening the Task-T context section (the template writes both language labels).
_CONTEXT_HEADING_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^##\s+[^\n]*(?:任务上下文|Task Context)[^\n]*$", re.MULTILINE
)

#: Client-side errors.
_ERROR_NO_TEMPLATE_URI: Final[str] = "The negotiation propose carries no template URI."
_ERROR_NO_SESSION: Final[str] = "The negotiation propose carries no valid negotiationContext."
_ERROR_UNKNOWN_KIND: Final[str] = "The negotiation propose template is not a sample negotiation template."
_ERROR_NO_PROPOSE: Final[str] = "The server sent a negotiation message that is not a Propose or Abort."
_ERROR_DECISION_WAIT: Final[str] = (
    "The decision provider stopped waiting without a decision; nothing was sent and the run "
    "failed (wiring error)."
)
