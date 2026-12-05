"""Errors of the vendor EMS connection."""

from __future__ import annotations

from typing import Final

import httpx


class EmsError(RuntimeError):
    """Base class of the vendor EMS errors."""


class EmsConfigError(EmsError):
    """Raised when the EMS configuration is incomplete."""


class EmsAuthError(EmsError):
    """Raised when the session token cannot be obtained."""


class EmsProtocolError(EmsError):
    """Raised on an unexpected HTTP status or SSE frame.

    Attributes:
        http_status: HTTP status of the failed exchange; ``None`` for a non-HTTP failure.
        retry_after: ``Retry-After`` of that response in seconds, when the EMS sent a usable one.
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.retry_after = retry_after


#: Delays before retrying a follow-up the vendor refused with ``TASK_STREAM_CONFLICT``. The vendor
#: asks the client to close the previous stream; the webhook path owns no stream, so a short
#: backoff is the only client-side action. The answer carries the same message id, so a vendor that
#: deduplicates retries does not apply the answer twice.
STREAM_CONFLICT_RETRY_DELAYS: Final[tuple[float, ...]] = (2.0, 4.0)

#: The vendor's HTTP 500 body when a context still has an SSE stream registered: ``Agent SSE lock
#: already held``. The SSE transport closes its own response as soon as the pure flow sees
#: ``INPUT_REQUIRED`` (``EmsSseTransport.send``), so there is nothing left for the client to close;
#: the remaining serialization is vendor-side. Deliberately not retried (2026-11-26 decision): a
#: retry could apply the same answer twice if the vendor processed it before releasing the lock.
SSE_LOCK_ERROR_MARKER: Final[str] = "agent sse lock"


def is_stream_conflict(exc: BaseException) -> bool:
    """Return whether one EMS error is the transient per-Task stream conflict."""
    if not isinstance(exc, EmsProtocolError) or exc.http_status != 409:
        return False
    message = str(exc)
    return "TASK_STREAM_CONFLICT" in message or "active stream" in message.lower()


def _sse_lock_note(body: str) -> str:
    """Return the vendor-lock explanation appended to an EMS error, or an empty string."""
    if SSE_LOCK_ERROR_MARKER in body.lower():
        return " (EMS-side SSE lock still held; the client does not retry)"
    return ""


def _http_error_detail(exc: httpx.HTTPError) -> str:
    """Return a self-describing HTTP error string.

    ``str(httpx.ReadTimeout())`` is empty, so the field UI showed a bare
    ``EMS A2A request failed:`` and the operator could not tell a timeout from a protocol error.
    """
    text = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


class EmsTimeoutError(EmsError):
    """Raised when a Task does not reach a terminal state within the budget."""


class EmsNegotiationRequiredError(EmsError):
    """Raised when the EMS answers with a message instead of creating a Task.

    This is a transport-level fact (no ``task`` frame), not a semantic guess: the sample does not
    implement the A2A-T negotiation fallback.

    Attributes:
        context_id: Context id the EMS expects the follow-up to carry, when present.
        text: Full text of the EMS message.
    """

    def __init__(self, context_id: str, text: str) -> None:
        self.context_id = context_id
        self.text = text
        detail = text.strip() or "the EMS asked for more information"
        super().__init__(f"The EMS did not create a Task: {detail}")


