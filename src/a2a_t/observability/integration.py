"""One-line integration helpers: retrofit built a2a-sdk clients + httpx traceparent (spec A2+D2).

``wrap_client`` (A2) retrofits observability onto an ALREADY CONSTRUCTED a2a-sdk
client — the counterpart of ``register_client_factory``, which only covers
clients produced AFTER registration: the client's ``_transport`` is replaced in
place with :class:`A2ATClientTransportDecorator`. A client without
``_transport`` is returned as-is (DEBUG); an already-wrapped transport is
returned as-is (idempotent).

``instrument_httpx`` (D2) generalizes the push-sender traceparent hook (spec
D1) to ANY httpx ``AsyncClient``-shaped object: a request event hook injects
the current span's W3C ``traceparent`` header on every outbound request — A2A
and non-A2A alike. Both functions are duck-typed and structural: httpx is
imported only under TYPE_CHECKING, the hook injects only while a valid span is
current, never overwrites an existing header, preserves prior event hooks, is
idempotent, and observability failures are swallowed with a WARNING and never
break the business flow (spec 8.2).
"""

from __future__ import annotations

import logging
from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any

from a2a_t.observability import _otel_compat
from a2a_t.observability.client.transport_decorator import A2ATClientTransportDecorator
from a2a_t.observability.config import A2ATObservabilityConfig
from a2a_t.observability.propagation import traceparent_from_span_context

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger("a2at.observability")

__all__ = ["instrument_httpx", "wrap_client"]


def _safe_getattr(obj: Any, name: str) -> Any:
    try:
        return getattr(obj, name)
    except Exception:  # noqa: BLE001 - structural access must never raise
        return None


def wrap_client(client: Any, *, config: A2ATObservabilityConfig | None = None) -> Any:
    """Replace the a2a-sdk client's ``_transport`` with the observability decorator (A2).

    For a client built before ``register_client_factory`` (or hand-constructed),
    this is the one-line retrofit: after the call, every client call flows
    through :class:`A2ATClientTransportDecorator` (a2a-java-parity spans,
    metrics, logs, traceparent injection). The client object itself is
    returned so the call can chain onto a construction expression. A client
    without ``_transport`` is returned unchanged with a DEBUG log; a transport
    already wrapped is returned unchanged (idempotent); a wrap failure is
    swallowed with a WARNING and the client is returned unobserved.
    """
    transport = _safe_getattr(client, "_transport")
    if transport is None:
        logger.debug("a2at: wrap_client: no _transport on %s; client returned as-is", type(client).__name__)
        return client
    if isinstance(transport, A2ATClientTransportDecorator):
        return client  # idempotent: transport already observed
    try:
        client._transport = A2ATClientTransportDecorator(transport, config=config)
    except Exception:  # noqa: BLE001 - observability never breaks business
        logger.warning("a2at: wrap_client failed; client returned unobserved", exc_info=True)
    return client


def instrument_httpx(client: Any, *, header_name: str = "traceparent") -> Any:
    """Add a request hook to an httpx ``AsyncClient`` injecting the current traceparent (D2).

    Covers ALL outbound requests of the client (A2A and non-A2A): while a
    valid span is current, its W3C ``traceparent`` is written to the request
    headers under ``header_name`` (default ``traceparent``). Existing headers
    — including a caller-provided traceparent — are never overwritten; prior
    ``event_hooks`` are preserved (the hook is appended). Duck-typed: any
    object with a ``_event_hooks`` mutable mapping works, httpx itself is
    imported only under TYPE_CHECKING. Idempotent; the client is returned so
    the call can chain onto a construction expression. Injections errors are
    swallowed with a WARNING and never break the request.
    """
    hooks_holder = _safe_getattr(client, "_event_hooks")
    if not isinstance(hooks_holder, MutableMapping):
        logger.debug(
            "a2at: instrument_httpx: no _event_hooks on %s; client returned as-is", type(client).__name__
        )
        return client
    try:
        existing = hooks_holder.setdefault("request", [])
        if any(getattr(hook, "_a2at_httpx_hook", False) for hook in existing):
            return client  # idempotent: already instrumented

        async def _traceparent_hook(request: httpx.Request) -> None:
            if not _otel_compat.is_enabled():
                return
            try:
                current: Any = _otel_compat.get_current_span()
                span_context = current.get_span_context() if current is not None else None
                if span_context is not None and getattr(span_context, "is_valid", False):
                    traceparent = traceparent_from_span_context(span_context)
                    if traceparent is not None and header_name not in request.headers:
                        request.headers[header_name] = traceparent
            except Exception:  # noqa: BLE001 - injection never breaks the request
                logger.warning("a2at: httpx traceparent injection failed", exc_info=True)

        hook: Any = _traceparent_hook
        hook._a2at_httpx_hook = True
        existing.append(_traceparent_hook)
    except Exception:  # noqa: BLE001 - hook installation never breaks business
        logger.warning("a2at: instrument_httpx hook installation failed", exc_info=True)
    return client
