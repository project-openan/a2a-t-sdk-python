"""Raw A2A client of a vendor EMS.

The vendor EMS (Huawei 910 test environment) does not publish an AgentCard and its A2A surface has
three non-standard behaviors the plain a2a-sdk client does not handle:

* the SSE stream never closes on its own; it only emits ``: heartbeat`` comments every 15 s;
* the first ``data:`` frame may be a ``message`` instead of a ``task`` (the EMS asks for missing
  information without creating a Task);
* task cancellation returns HTTP 503.

This module talks to the wire directly: it caches the session token, sends
``POST <base>/message:stream``, skips heartbeat comments, leaves the stream after an idle window,
falls back to ``GET <base>/tasks/{id}`` polling, and keeps a redacted ``wire.jsonl`` of the
exchange. The normalized events it produces still go through
:func:`data_model.stream_events.normalize_event`, so the existing client flow keeps working.

Connection settings live in :mod:`ossagent.a2a.a2a_client.transport.config`, errors in
:mod:`ossagent.a2a.a2a_client.transport.errors`, frame helpers in
:mod:`ossagent.a2a.a2a_client.transport.helpers`, and the two transports in
:mod:`ossagent.a2a.a2a_client.transport.sse` / :mod:`ossagent.a2a.a2a_client.transport.push`. This module
keeps the historical import surface unchanged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from infra.tracing.trace import (
    PHASE_DISPATCH,
    PHASE_EXECUTION,
    current_trace,
)
from infra.tracing.propagation import (
    current_downstream_trace_id,
    current_parent_span_id,
    span_traceparent,
    vendor_request_span,
)

from ossagent.a2a.a2a_client.transport import helpers as _helpers
from ossagent.a2a.a2a_client.transport.config import EmsConfig
from ossagent.a2a.a2a_client.transport.errors import (
    SSE_LOCK_ERROR_MARKER,
    STREAM_CONFLICT_RETRY_DELAYS,
    EmsAuthError,
    EmsConfigError,
    EmsError,
    EmsNegotiationRequiredError,
    EmsProtocolError,
    EmsTimeoutError,
    _http_error_detail,
    _sse_lock_note,
    is_stream_conflict,
)
from ossagent.a2a.a2a_client.transport.helpers import (
    _WIRE_UNSET,
    DEFAULT_EMS_CONNECT_TIMEOUT_SECONDS,
    EMS_TERMINAL_STATES,
    _ems_span,
    _excerpt,
    _failure_headers,
    _first_str,
    _frame_error_message,
    _is_hex,
    _optional_str,
    _positive_number,
    _response_headers,
    _retry_after_seconds,
    _task_state,
)
from ossagent.a2a.a2a_client.transport.sse import EmsSseTransport
from ossagent.a2a.a2a_client.transport.push import EmsWebhookTransport
from ossagent.a2a.a2a_client.wire_log import redact

__all__ = [
    "DEFAULT_EMS_CONNECT_TIMEOUT_SECONDS",
    "EMS_TERMINAL_STATES",
    "SSE_LOCK_ERROR_MARKER",
    "STREAM_CONFLICT_RETRY_DELAYS",
    "EmsAuthError",
    "EmsClient",
    "EmsConfig",
    "EmsConfigError",
    "EmsError",
    "EmsNegotiationRequiredError",
    "EmsProtocolError",
    "EmsSseTransport",
    "EmsTimeoutError",
    "EmsWebhookTransport",
    "is_stream_conflict",
]

# Historical private helper imported by the client flow tests.
_frame_to_event = _helpers._frame_to_event

_LOGGER = logging.getLogger("ran_energy_saving.ems_client")

class EmsClient:
    """Session token, raw SSE stream, task polling and wire log of one vendor EMS."""

    def __init__(
        self,
        config: EmsConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        wire_root: Path | None = None,
    ) -> None:
        """Create one client.

        Args:
            config: resolved EMS settings.
            http_client: optional injected HTTP client (tests); the caller owns it.
            wire_root: optional directory root for ``<runId>/wire.jsonl``.
        """
        self._config = config
        self._http = http_client or httpx.AsyncClient(
            verify=config.verify_tls,
            trust_env=False,
            timeout=config.request_timeout,
        )
        self._owns_http = http_client is None
        self._token = ""
        self._token_deadline = 0.0
        self._token_lock = asyncio.Lock()
        self._wire_root = wire_root
        self._wire_path: Path | None = None
        # Polls and picker calls repeat the same success headers; record them once per key so a
        # long task does not add a full header block to every poll.
        self._response_header_seen: set[str] = set()
        # One EmsClient is shared by concurrent runs; the context variable keeps
        # each request's wire file private to its own asyncio task.
        self._wire_var: ContextVar[Path | None | object] = ContextVar(f"a2at_ems_wire_{id(self)}", default=_WIRE_UNSET)
        #: SDK client-call observation, enabled by the runtime in ``both`` mode. When set, every
        #: message send opens one SDK CLIENT span under the business request span.
        self._sdk_config: Any | None = None
        self._sdk_attributes: Mapping[str, object] | None = None

    def enable_client_call_tracing(
        self,
        *,
        config: Any,
        attributes: Mapping[str, object] | None = None,
    ) -> None:
        """Open one A2A-T SDK CLIENT span per message send.

        The span nests under the business request span, so the vendor's SERVER span joins a
        protocol span that is itself part of the run's business subtree.
        """
        self._sdk_config = config
        self._sdk_attributes = attributes

    @contextmanager
    def _client_call(
        self,
        operation: str,
        payload: Mapping[str, object],
        headers: dict[str, str],
    ) -> Iterator[None]:
        """Open the SDK CLIENT span of one message send, when tracing is enabled.

        The parent is the business span traceparent already in ``headers``; the SDK call
        overwrites that header with its own span, so the vendor joins the protocol span while
        the span itself nests under the sample's EMS operation.
        """
        if self._sdk_config is None:
            yield
            return
        from a2a_t.observability import a2at_client_call

        message = payload.get("message")
        fields = message if isinstance(message, Mapping) else {}
        metadata = fields.get("metadata")
        with a2at_client_call(
            operation,
            headers=headers,
            task_id=_optional_str(fields.get("taskId")),
            context_id=_optional_str(fields.get("contextId")),
            message_id=_optional_str(fields.get("messageId")),
            message_metadata=metadata if isinstance(metadata, Mapping) else None,
            attributes=self._sdk_attributes,
            config=self._sdk_config,
        ):
            _LOGGER.info(
                "ems client call traceparent: %s",
                headers.get("traceparent", "") or "<empty>",
            )
            yield

    @property
    def config(self) -> EmsConfig:
        """Return the resolved settings."""
        return self._config

    def _current_wire_path(self) -> Path | None:
        """Return this task's wire path, falling back to the instance value."""
        value = self._wire_var.get()
        if value is _WIRE_UNSET:
            return self._wire_path
        return value if isinstance(value, Path) else None

    def set_wire_path(self, path: Path | None) -> None:
        """Set the ``wire.jsonl`` path of the current run; ``None`` disables the log."""
        self._wire_path = path
        self._wire_var.set(path)

    def set_run(self, run_id: str | None) -> None:
        """Point the wire log at ``<wire_root>/<run_id>/wire.jsonl``."""
        if self._wire_root is None or not run_id:
            self._wire_path = None
            self._wire_var.set(None)
            return
        self._wire_path = self._wire_root / run_id / "wire.jsonl"
        self._wire_var.set(self._wire_path)

    async def token(self) -> str:
        """Return a valid session token, refreshing it before it expires.

        Raises:
            EmsAuthError: when the token endpoint rejects the credentials or returns no token.
        """
        now = time.monotonic()
        if self._token and now < self._token_deadline:
            return self._token
        async with self._token_lock:
            now = time.monotonic()
            if self._token and now < self._token_deadline:
                return self._token
            payload = {
                "grantType": "password",
                "userName": self._config.token_user,
                "value": self._config.token_value,
            }
            try:
                with vendor_request_span("EMS session token", attributes={"url": self._config.token_url}) as span:
                    response = await self._http.put(
                        self._config.token_url,
                        json=payload,
                        headers=self._traceparent_headers(span),
                        timeout=self._config.request_timeout,
                    )
            except httpx.HTTPError as exc:
                raise EmsAuthError(f"EMS token request failed: {_http_error_detail(exc)}") from exc
            if response.status_code != 200:
                raise EmsAuthError(f"EMS token request returned HTTP {response.status_code}: {_excerpt(response.text)}")
            try:
                data = response.json()
            except ValueError as exc:
                raise EmsAuthError("EMS token response is not JSON") from exc
            access_session = _first_str(data, "accessSession", "access_session", "accessToken")
            if not access_session:
                raise EmsAuthError("EMS token response carries no accessSession")
            expires = _positive_number(data.get("expires"), default=1800.0)
            ttl = max(1.0, expires - self._config.token_refresh_skew)
            self._token = access_session
            self._token_deadline = now + ttl
            _LOGGER.info("EMS session token acquired (ttl=%.0fs)", ttl)
            _ems_span(
                phase=PHASE_DISPATCH,
                title="RAN session token acquired",
                title_key="emsToken",
                detail={"expiresInSeconds": round(ttl)},
            )
            return self._token

    def _headers(
        self,
        token: str,
        extension_header: str,
        *,
        span: object | None = None,
    ) -> dict[str, str]:
        """Return the headers of one A2A call."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {token}",
            "X-Auth-Token": token,
            "A2A-Version": "1.0",
        }
        headers.update(self._traceparent_headers(span))
        if extension_header:
            headers["A2A-Extensions"] = extension_header
            headers["X-A2A-Extensions"] = extension_header
        return headers

    def _traceparent_headers(self, span: object | None = None) -> dict[str, str]:
        """Return the W3C header of the request span, empty when the call is not traced."""
        traceparent = self._traceparent(span)
        return {"traceparent": traceparent} if traceparent else {}

    def _traceparent(self, span: object | None = None) -> str:
        """Return the W3C ``traceparent`` correlating this call with the sample run.

        The header names the span created for *this* request: the vendor joins its backend trace
        to that ``span-id``, so a generated id would leave the parent dangling. Without an
        exporter span the run root (or the downstream id's stable parent) is used; only a call
        with no span and no bound parent falls back to a generated id. Empty when the call runs
        outside a traced run.
        """
        span_header = span_traceparent(span)
        if span_header:
            return span_header
        trace_id = current_downstream_trace_id() or str(current_trace().run_id or "").strip().lower()
        if not _is_hex(trace_id, 32) or trace_id == "0" * 32:
            return ""
        span_id = current_parent_span_id() or uuid.uuid4().hex[:16]
        return f"00-{trace_id}-{span_id}-01"

    async def stream_message(
        self,
        payload: Mapping[str, object],
        *,
        extension_header: str = "",
    ) -> AsyncIterator[dict[str, object]]:
        """Send one message and yield its raw ``data:`` frames.

        The iterator ends when the stream closes or no ``data:`` frame arrives within
        ``idle_timeout`` seconds. Heartbeat comments are skipped.

        Raises:
            EmsAuthError: when the token cannot be acquired.
            EmsProtocolError: on a non-200 response or a malformed frame.
        """
        token = await self.token()
        url = f"{self._config.a2a_base}/message:stream"
        # The business span covers the whole A2A stream exchange. The SDK CLIENT span nests
        # under it, and its id is what the vendor receives in ``traceparent``.
        with vendor_request_span("EMS message:stream", attributes={"url": url}) as span:
            headers = self._headers(token, extension_header, span=span)
            with self._client_call("SendStreamingMessage", payload, headers):
                # Debug only: one line per EMS call is noise at INFO, and the wire log already
                # keeps the exact header. This copy names the id the vendor receives, including
                # ``<empty>`` when the call runs untraced.
                _LOGGER.debug(
                    "EMS wire traceparent: %s", headers.get("traceparent", "") or "<empty>"
                )
                self._write_wire("out", method="POST", url=url, headers=headers, body=dict(payload))
                _ems_span(
                    phase=PHASE_DISPATCH,
                    title="RAN A2A stream opened",
                    title_key="emsStream",
                    detail={"url": url, "a2aT": bool(extension_header)},
                )
                timeout = httpx.Timeout(
                    self._config.send_timeout,
                    connect=min(DEFAULT_EMS_CONNECT_TIMEOUT_SECONDS, self._config.send_timeout),
                )
                started = time.monotonic()
                try:
                    async with self._http.stream(
                        "POST", url, json=dict(payload), headers=headers, timeout=timeout
                    ) as response:
                        if response.status_code != 200:
                            body = (await response.aread()).decode("utf-8", "replace")
                            self._record_failure_response(
                                response,
                                url=url,
                                elapsed_seconds=time.monotonic() - started,
                            )
                            raise EmsProtocolError(
                                f"EMS A2A request returned HTTP {response.status_code}: "
                                f"{_excerpt(body)}{_sse_lock_note(body)}",
                                http_status=response.status_code,
                                retry_after=_retry_after_seconds(response),
                            )
                        self._record_success_response(
                            response,
                            url=url,
                            elapsed_seconds=time.monotonic() - started,
                            stream=True,
                        )
                        lines = response.aiter_lines()
                        # The EMS emits ``: heartbeat`` every 15 s forever, so an idle window
                        # measured between *any* two lines never expires: the stream hung for
                        # minutes after the Task went to WORKING and never reached polling.
                        # Only a ``data:`` frame proves progress; heartbeats are skipped without
                        # moving ``idle_deadline``. Once a Task is known, a process with a
                        # background tracker leaves the stream sooner and hands that Task over;
                        # a negotiation without a Task keeps the normal window.
                        idle_timeout = self._config.idle_timeout
                        idle_deadline = time.monotonic() + idle_timeout
                        while True:
                            remaining = idle_deadline - time.monotonic()
                            if remaining <= 0:
                                # The switch to polling is a poll operation: the wire log keeps
                                # it, the session trace does not.
                                self._write_wire(
                                    "in",
                                    line=f": idle {idle_timeout:g}s without a data frame; polling",
                                )
                                _LOGGER.debug(
                                    "RAN stream idle for %gs; switching to task polling",
                                    idle_timeout,
                                )
                                break
                            try:
                                line = await asyncio.wait_for(anext(lines), timeout=remaining)
                            except StopAsyncIteration:
                                break
                            except asyncio.TimeoutError:
                                continue
                            self._write_wire("in", line=line)
                            if not line.startswith("data:"):
                                # ``: heartbeat`` comments and blank separator lines; they do
                                # not reset the deadline.
                                continue
                            raw = line[5:].strip()
                            if not raw:
                                continue
                            idle_deadline = time.monotonic() + idle_timeout
                            try:
                                frame = json.loads(raw)
                            except json.JSONDecodeError as exc:
                                self.record_error(
                                    "ParseError",
                                    f"Invalid SSE data frame: {_excerpt(raw)}",
                                    {"line": line},
                                )
                                raise EmsProtocolError(
                                    f"Invalid SSE data frame: {_excerpt(raw)}"
                                ) from exc
                            if not isinstance(frame, dict):
                                self.record_error(
                                    "ParseError",
                                    "SSE data frame is not a JSON object",
                                    frame,
                                )
                                raise EmsProtocolError("SSE data frame is not a JSON object")
                            if "error" in frame:
                                message = _frame_error_message(frame)
                                self.record_error("EmsProtocolError", message, frame)
                                _ems_span(
                                    phase=PHASE_EXECUTION,
                                    title="RAN side returned an error frame",
                                    title_key="emsError",
                                    detail={"message": message[:1000]},
                                )
                                raise EmsProtocolError(message)
                            if self._config.defer_to_tracker and "task" in frame:
                                task = frame.get("task")
                                if isinstance(task, Mapping) and isinstance(task.get("id"), str):
                                    # The Task is now known: a process-owned tracker can take
                                    # over after the shorter silence instead of occupying this
                                    # stream for the budget.
                                    idle_timeout = self._config.poll_after_silence
                                    idle_deadline = time.monotonic() + idle_timeout
                            yield frame
                except httpx.HTTPError as exc:
                    raise EmsProtocolError(
                        f"EMS A2A request failed: {_http_error_detail(exc)}"
                    ) from exc

    async def send_message(
        self,
        payload: Mapping[str, object],
        *,
        extension_header: str = "",
    ) -> dict[str, object]:
        """Send one non-streaming ``message:send`` request and return its JSON reply.

        The real EMS uses this endpoint for direct machine-to-machine integration; task progress
        is delivered through the registered webhook instead of an SSE stream.

        Raises:
            EmsAuthError: when the token cannot be acquired.
            EmsProtocolError: on a non-200 response or a non-object body.
        """
        token = await self.token()
        url = f"{self._config.a2a_base}/message:send"
        # The request span is the parent the vendor's backend joins to; it must exist before
        # the header is built and cover the actual send.
        with vendor_request_span("EMS message:send", attributes={"url": url}) as span:
            headers = self._headers(token, extension_header, span=span)
            headers["Accept"] = "application/json"
            with self._client_call("SendMessage", payload, headers):
                # Debug only: one line per EMS call is noise at INFO, and the wire log already
                # keeps the exact header. This copy names the id the vendor receives, including
                # ``<empty>`` when the call runs untraced.
                _LOGGER.debug(
                    "EMS wire traceparent: %s", headers.get("traceparent", "") or "<empty>"
                )
                self._write_wire("out", method="POST", url=url, headers=headers, body=dict(payload))
                _ems_span(
                    phase=PHASE_DISPATCH,
                    title="RAN A2A message sent",
                    title_key="emsSend",
                    detail={"url": url, "a2aT": bool(extension_header)},
                )
                timeout = httpx.Timeout(
                    self._config.send_timeout,
                    connect=min(DEFAULT_EMS_CONNECT_TIMEOUT_SECONDS, self._config.send_timeout),
                )
                started = time.monotonic()
                try:
                    response = await self._http.post(
                        url,
                        json=dict(payload),
                        headers=headers,
                        timeout=timeout,
                    )
                except httpx.HTTPError as exc:
                    raise EmsProtocolError(
                        f"EMS A2A request failed: {_http_error_detail(exc)}"
                    ) from exc
        if response.status_code != 200:
            body = response.text
            headers_seen = _failure_headers(response)
            self._record_failure_response(
                response,
                url=url,
                elapsed_seconds=time.monotonic() - started,
            )
            message = (
                f"EMS A2A request returned HTTP {response.status_code}: {_excerpt(body)}"
                f"{_sse_lock_note(body)}"
            )
            self.record_error(
                "EmsProtocolError",
                message,
                body,
                status=response.status_code,
                headers=headers_seen,
            )
            raise EmsProtocolError(
                message,
                http_status=response.status_code,
                retry_after=_retry_after_seconds(response),
            )
        try:
            body = response.json()
        except ValueError as exc:
            self.record_error("ParseError", "EMS response is not JSON", response.text)
            raise EmsProtocolError("EMS A2A response is not JSON") from exc
        if not isinstance(body, dict):
            self.record_error("ParseError", "EMS response is not a JSON object", body)
            raise EmsProtocolError("EMS A2A response is not a JSON object")
        self._record_success_response(
            response,
            url=url,
            elapsed_seconds=time.monotonic() - started,
            body=body,
        )
        if "error" in body:
            message = _frame_error_message(body)
            self.record_error("EmsProtocolError", message, body)
            _ems_span(
                phase=PHASE_EXECUTION,
                title="RAN side returned an error frame",
                title_key="emsError",
                detail={"message": message[:1000]},
            )
            raise EmsProtocolError(message)
        return body

    async def get_task(self, task_id: str) -> dict[str, object]:
        """Return one Task document.

        Raises:
            EmsProtocolError: on a non-200 response or a non-object body.
        """
        token = await self.token()
        url = f"{self._config.a2a_base}/tasks/{task_id}"
        started = time.monotonic()
        # A Task read is the polling channel: it carries the run context but gets no dedicated
        # span, because long tasks poll for days and a span per poll would flood the trace.
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "X-Auth-Token": token,
            "A2A-Version": "1.0",
            **self._traceparent_headers(),
        }
        try:
            response = await self._http.get(url, headers=headers, timeout=self._config.request_timeout)
        except httpx.HTTPError as exc:
            raise EmsProtocolError(f"EMS task request failed: {_http_error_detail(exc)}") from exc
        if response.status_code != 200:
            self._record_failure_response(response, url=url, elapsed_seconds=time.monotonic() - started)
            raise EmsProtocolError(
                f"EMS task request returned HTTP {response.status_code}: {_excerpt(response.text)}",
                http_status=response.status_code,
                retry_after=_retry_after_seconds(response),
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise EmsProtocolError("EMS task response is not JSON") from exc
        if not isinstance(data, dict):
            raise EmsProtocolError("EMS task response is not a JSON object")
        task = data.get("task")
        self._record_success_response(
            response,
            url=url,
            elapsed_seconds=time.monotonic() - started,
            once_key=f"task:{task_id}",
        )
        return task if isinstance(task, dict) else data

    async def list_tasks(self) -> dict[str, object]:
        """Return the EMS task list document (the EMS keeps the latest 50)."""
        token = await self.token()
        url = f"{self._config.a2a_base}/tasks"
        started = time.monotonic()
        with vendor_request_span("EMS task:list", attributes={"url": url}) as span:
            headers = {
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "X-Auth-Token": token,
                "A2A-Version": "1.0",
                **self._traceparent_headers(span),
            }
            try:
                response = await self._http.get(url, headers=headers, timeout=self._config.request_timeout)
            except httpx.HTTPError as exc:
                raise EmsProtocolError(f"EMS task list request failed: {_http_error_detail(exc)}") from exc
        if response.status_code != 200:
            self._record_failure_response(response, url=url, elapsed_seconds=time.monotonic() - started)
            raise EmsProtocolError(
                f"EMS task list returned HTTP {response.status_code}: {_excerpt(response.text)}",
                http_status=response.status_code,
                retry_after=_retry_after_seconds(response),
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise EmsProtocolError("EMS task list response is not JSON") from exc
        self._record_success_response(
            response,
            url=url,
            elapsed_seconds=time.monotonic() - started,
            once_key="tasks",
        )
        return data if isinstance(data, dict) else {}

    async def cancel_task(self, task_id: str) -> bool:
        """Cancel one Task; ``False`` when the EMS answers the known HTTP 503.

        Raises:
            EmsProtocolError: on an unexpected status.
        """
        token = await self.token()
        url = f"{self._config.a2a_base}/tasks/{task_id}:cancel"
        started = time.monotonic()
        with vendor_request_span("EMS task:cancel", attributes={"taskId": task_id}) as span:
            headers = {
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "X-Auth-Token": token,
                "A2A-Version": "1.0",
                **self._traceparent_headers(span),
            }
            # A cancel is issued after the run's observation window, often from another task; the
            # request itself is the only place its traceparent can be verified afterwards.
            self._write_wire("out", method="POST", url=url, headers=headers, body={"id": task_id})
            try:
                # The EMS answers 500 INTERNAL for an empty or ``{"taskId": …}`` body.
                response = await self._http.post(
                    url, headers=headers, json={"id": task_id}, timeout=self._config.request_timeout
                )
            except httpx.HTTPError as exc:
                raise EmsProtocolError(f"EMS cancel request failed: {_http_error_detail(exc)}") from exc
        if response.status_code == 503:
            _LOGGER.warning("EMS cancel is unsupported (HTTP 503) for task %s", task_id)
            _ems_span(
                phase=PHASE_EXECUTION,
                title="RAN cancel unavailable (HTTP 503)",
                title_key="emsCancel",
                detail={"taskId": task_id},
            )
            self._record_success_response(
                response,
                url=url,
                elapsed_seconds=time.monotonic() - started,
                once_key=f"cancel:{task_id}",
            )
            return False
        if response.status_code >= 400:
            self._record_failure_response(response, url=url, elapsed_seconds=time.monotonic() - started)
            raise EmsProtocolError(
                f"EMS cancel returned HTTP {response.status_code}: {_excerpt(response.text)}",
                http_status=response.status_code,
                retry_after=_retry_after_seconds(response),
            )
        self._record_success_response(
            response,
            url=url,
            elapsed_seconds=time.monotonic() - started,
            once_key=f"cancel:{task_id}",
        )
        return True

    async def wait_for_terminal(self, task_id: str, *, timeout: float | None = None) -> dict[str, object]:
        """Poll one Task until it reaches a terminal state.

        Args:
            task_id: Task to poll.
            timeout: Budget in seconds; defaults to ``request_timeout``.

        Raises:
            EmsTimeoutError: when the Task is still running at the deadline.
        """
        budget = self._config.request_timeout if timeout is None else timeout
        deadline = time.monotonic() + budget
        last_state = ""
        while True:
            task = await self.get_task(task_id)
            last_state = _task_state(task)
            if last_state in EMS_TERMINAL_STATES:
                return task
            if time.monotonic() >= deadline:
                raise EmsTimeoutError(
                    f"Task {task_id} did not reach a terminal state within {budget:g}s "
                    f"(last state: {last_state or 'unknown'})"
                )
            # Polling is the backup channel: the observation stays in the wire log and the debug
            # log, never in the session trace or the demo state.
            self._write_wire("poll", task_id=task_id, state=last_state)
            _LOGGER.debug("RAN task %s polled: %s", task_id, last_state or "unknown")
            await asyncio.sleep(self._config.poll_interval)

    async def aclose(self) -> None:
        """Close the owned HTTP client."""
        if self._owns_http:
            await self._http.aclose()

    def _record_failure_response(
        self,
        response: httpx.Response,
        *,
        url: str,
        elapsed_seconds: float,
    ) -> None:
        """Record a non-200 response as an ``in`` frame in ``wire.jsonl``.

        A successful exchange writes its reply body; a failed one used to write nothing, so the
        status, the response headers and the time it took were lost. The vendor answers a quota
        rejection with an empty body, which made a rate-limited call indistinguishable from a
        call that was never logged.
        """
        self._write_wire(
            "in",
            method=response.request.method,
            url=url,
            status=response.status_code,
            headers=_failure_headers(response),
            body=response.text or None,
            elapsedMs=int(elapsed_seconds * 1000),
        )

    def _record_success_response(
        self,
        response: httpx.Response,
        *,
        url: str,
        elapsed_seconds: float,
        body: object | None = None,
        stream: bool = False,
        once_key: str = "",
    ) -> None:
        """Record one successful EMS response, including its headers, in ``wire.jsonl``.

        A vendor may echo its own trace id, request id or quota state on a successful response; the
        body alone cannot prove whether it did. Headers are captured in full and credentials are
        masked by :func:`redact` in ``_append_wire``. ``once_key`` keeps routine polls / task-list
        calls from adding the same header block to every poll of a long task.

        Args:
            response: successful HTTP response.
            url: request URL (the response may not carry a request in tests).
            elapsed_seconds: time to the response headers.
            body: parsed body, when the caller already has it.
            stream: mark the record as the stream opening (the body arrives as line records).
            once_key: optional key deduplicating repeated calls; empty records every response.
        """
        if once_key and once_key in self._response_header_seen:
            return
        request = getattr(response, "request", None)
        fields: dict[str, object] = {
            "method": getattr(request, "method", ""),
            "url": url,
            "status": response.status_code,
            "headers": _response_headers(response),
            "elapsedMs": int(elapsed_seconds * 1000),
        }
        if body is not None:
            fields["body"] = body
        if stream:
            fields["stream"] = True
        self._write_wire("in", **fields)
        if once_key:
            self._response_header_seen.add(once_key)

    def record_inbound(
        self,
        frame: Mapping[str, object],
        *,
        source: str,
        dropped: str = "",
    ) -> None:
        """Record one inbound push or poll reply in ``wire.jsonl`` (best effort).

        A vendor push never passes through ``message:send``, so without this the wire log proves
        only what the client sent. Failing to record must not change the protocol result. A frame
        the flow ignores is still recorded verbatim; ``dropped`` explains why it did not run.
        """
        try:
            fields: dict[str, object] = {"source": source}
            if dropped:
                fields["dropped"] = dropped
            self._write_wire("in", **fields, body=dict(frame))
        except Exception:  # noqa: BLE001 - observability must never change the protocol result
            _LOGGER.warning("failed to record an inbound %s frame in the wire log", source, exc_info=True)

    def _write_wire(self, direction: str, **fields: object) -> None:
        """Append one redacted record to the run's ``wire.jsonl``."""
        path = self._current_wire_path()
        if not self._config.wire_log or path is None:
            return
        record: dict[str, object] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "dir": direction,
            **fields,
        }
        self._append_wire(path, record)

    def record_error(
        self,
        kind: str,
        message: str,
        frame: object | None = None,
        *,
        status: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Append one failed exchange to ``wire-error.jsonl``.

        The SDK or the raw reader may reject a frame before any ``wire.jsonl`` record is written;
        this keeps the frame that explains the failure. ``status``/``headers`` carry the parts of
        an HTTP rejection the body does not (the vendor's 429 body is empty).
        """
        path = self._current_wire_path()
        if not self._config.wire_log or path is None:
            return
        record: dict[str, object] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "type": kind,
            "message": message,
        }
        if frame is not None:
            record["frame"] = frame
        if status is not None:
            record["status"] = status
        if headers:
            record["headers"] = dict(headers)
        self._append_wire(path.with_name("wire-error.jsonl"), record)

    def _append_wire(self, path: Path, record: Mapping[str, object]) -> None:
        """Append one redacted record to a wire log file."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(redact(record), ensure_ascii=False) + "\n")
        except OSError:
            _LOGGER.debug("wire log write failed", exc_info=True)


