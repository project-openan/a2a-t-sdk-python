# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""A2ATObservabilityConfig: public switches (explicit > env > default) + internal settings.

Public fields (7): ``enabled`` (env A2AT_OBSERVABILITY_ENABLED, default true),
``trace_enabled`` / ``metric_enabled`` / ``log_enabled`` (env A2AT_TRACE_ENABLED /
A2AT_METRIC_ENABLED / A2AT_LOG_ENABLED, default true), ``endpoint`` (env
OTEL_EXPORTER_OTLP_ENDPOINT, None → Console fallback), ``protocol`` (env
A2AT_EXPORTER_PROTOCOL > OTEL_EXPORTER_OTLP_PROTOCOL, default "grpc") and
``service_name`` (env OTEL_SERVICE_NAME,
None → "a2a-t-agent" at use site). Explicit constructor arguments always beat env;
unset fields are resolved from env in ``__post_init__`` so attribute access always
yields a concrete value.

Internal (non-exported) fields carry the business regexes, payload-extraction
switches, redaction callback and the server-side parent-context provider
(``parent_context_provider``: per-request ``Callable[[Any], Any] | None``
returning ``Context | SpanContext | str | None``, coerced uniformly; called
per request so it must be fast and non-blocking; exceptions are swallowed
with a WARN and the next resolution tier applies). ``otlp_headers``
(``Mapping[str, str] | None``, ``repr=False``) carries OTLP exporter headers
for authenticated collectors (e.g. Bearer tokens): it is excluded from ``repr``
so secrets never leak into logs or exception traces; an explicit value beats
the ``OTEL_EXPORTER_OTLP_HEADERS`` env var, which is resolved at setup time.
They stay None-sentinels with lazily-resolved
``resolved_*`` properties so env changes remain monkeypatch-friendly after
construction. The ``invoke_*`` methods keep the v2 guarded-invocation surface,
now backed by the configured regexes.

Data volume control (spec F), all opt-in / default = current behavior:
``event_span_enabled`` (env A2AT_EVENT_SPAN_ENABLED, default true — gates ONLY
per-event spans; entry/negotiation/push spans and event logs stay on),
``span_filter`` (creation-time ``Callable[[str, Mapping[str, Any]], bool]``
gate over SDK-created spans: False = skip the span; filter errors are
swallowed with a WARN and default to creating the span), ``scope_allowlist``
(instrumentation-scope allowlist, effective only for the SDK auto-installed
TracerProvider via a sampler wrapper) and ``sampler`` (pass-through OTel
Sampler for the SDK auto-installed provider).

Semantic attribute extension (spec G): ``attribute_provider``
(``Callable[[str, Mapping], Mapping] | None``) — called at server entry-span
attribute-write time with the span name and an attribute snapshot; the returned
Mapping's items are written onto the span. The raw span object is never handed
out (no reference survives past the write); a raising provider is swallowed
with a WARN and the extra attributes are omitted.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from a2a_t.observability.attributes import ATTR_AUTHORIZATION_POLICY_OPERATION_TYPE

logger = logging.getLogger("a2at.observability")

AttributeValueProvider = Callable[[Mapping[str, Any]], "str | None"]
AuthorizationProvider = Callable[[Mapping[str, Any]], "Mapping[str, str] | None"]


def _to_bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return _to_bool(raw)


@dataclass
class A2ATObservabilityConfig:
    """Configuration of the A2A-T observability adapters (explicit > env > default)."""

    enabled: bool | None = None
    trace_enabled: bool | None = None
    metric_enabled: bool | None = None
    log_enabled: bool | None = None
    endpoint: str | None = None
    protocol: str | None = None
    service_name: str | None = None

    task_type_regex: str | None = None
    notification_topic_regex: str | None = None
    authorization_policy_operation_type_regex: str | None = None
    extract_request: bool | None = None
    extract_response: bool | None = None
    payload_log_enabled: bool | None = None
    payload_log_max_length: int | None = None
    otlp_headers: Mapping[str, str] | None = field(default=None, repr=False)
    parent_context_provider: Callable[[Any], Any] | None = None
    payload_redactor: Callable[[str], str] | None = None

    # Data volume control (spec F) — all opt-in, default = current behavior.
    event_span_enabled: bool | None = None
    span_filter: Callable[[str, Mapping[str, Any]], bool] | None = None
    scope_allowlist: tuple[str, ...] | None = None
    sampler: Any | None = None

    # Semantic attribute extension point (spec G) — user extra span attributes
    # via ``Callable[[str, Mapping], Mapping]``: receives the span name and a
    # snapshot of the request attributes, returns extra attributes to write.
    # The raw span is NEVER exposed (no reference can be held past the write).
    attribute_provider: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None

    def __post_init__(self) -> None:
        if self.enabled is None:
            self.enabled = _env_bool("A2AT_OBSERVABILITY_ENABLED", True)
        if self.trace_enabled is None:
            self.trace_enabled = _env_bool("A2AT_TRACE_ENABLED", True)
        if self.metric_enabled is None:
            self.metric_enabled = _env_bool("A2AT_METRIC_ENABLED", True)
        if self.log_enabled is None:
            self.log_enabled = _env_bool("A2AT_LOG_ENABLED", True)
        if self.endpoint is None:
            self.endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or None
        if self.protocol is None:
            # E2: A2AT_EXPORTER_PROTOCOL > OTEL_EXPORTER_OTLP_PROTOCOL (standard
            # OTel variable) > default grpc.
            self.protocol = (
                os.getenv("A2AT_EXPORTER_PROTOCOL", "").strip()
                or os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "").strip()
                or "grpc"
            )
        if self.service_name is None:
            self.service_name = os.getenv("OTEL_SERVICE_NAME") or None

    @property
    def resolved_extract_request(self) -> bool:
        if self.extract_request is not None:
            return self.extract_request
        return _to_bool(os.getenv("A2AT_EXTRACT_REQUEST", "false"))

    @property
    def resolved_extract_response(self) -> bool:
        if self.extract_response is not None:
            return self.extract_response
        return _to_bool(os.getenv("A2AT_EXTRACT_RESPONSE", "false"))

    @property
    def resolved_payload_log_enabled(self) -> bool:
        if self.payload_log_enabled is not None:
            return self.payload_log_enabled
        return _to_bool(os.getenv("A2AT_LOGS_PAYLOAD_ENABLED", "false"))

    @property
    def resolved_payload_log_max_length(self) -> int:
        if self.payload_log_max_length is not None:
            return self.payload_log_max_length
        try:
            return int(os.getenv("A2AT_LOGS_PAYLOAD_MAX_LENGTH", "4096"))
        except ValueError:
            return 4096

    @property
    def resolved_event_span_enabled(self) -> bool:
        """F: per-event span switch (env A2AT_EVENT_SPAN_ENABLED, default true).

        Gates ONLY per-event spans (``*-event``); entry/negotiation/push spans
        and event logs are unaffected.
        """
        if self.event_span_enabled is not None:
            return self.event_span_enabled
        return _env_bool("A2AT_EVENT_SPAN_ENABLED", True)

    def invoke_span_filter(self, span_name: str, attributes: Mapping[str, Any]) -> bool:
        """F: creation-time gate over SDK-created spans; False = skip the span.

        Called BEFORE ``start_span`` with the span name and a snapshot of the
        attributes collected so far (a defensive copy — later mutation of the
        caller's mapping never reaches the filter). Third-party spans are never
        routed here. A raising filter is swallowed with a WARN and defaults to
        CREATING the span: a broken filter must never silently drop telemetry.
        """
        if self.span_filter is None:
            return True
        try:
            return bool(self.span_filter(span_name, dict(attributes)))
        except Exception:  # noqa: BLE001 - a broken filter never drops spans
            logger.warning("a2at: span_filter raised for %s; span created by default", span_name, exc_info=True)
            return True

    def invoke_attribute_provider(self, span_name: str, attributes: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """G: user extra span attributes; the raw span is never exposed.

        Calls ``attribute_provider(span_name, attributes)`` with the span name
        and a snapshot (defensive copy) of the request attributes collected so
        far; the returned Mapping's items are written onto the span by the
        caller. None (or a non-Mapping return) means no extra attributes. A
        raising provider is swallowed with a WARN — never breaks the business
        flow nor the span itself.
        """
        if self.attribute_provider is None:
            return None
        try:
            extra = self.attribute_provider(span_name, dict(attributes))
        except Exception:  # noqa: BLE001 - a broken provider never breaks business
            logger.warning("a2at: attribute_provider raised for %s; extra attributes omitted", span_name, exc_info=True)
            return None
        return extra if isinstance(extra, Mapping) else None

    def _invoke(self, name: str, provider: Callable[..., Any] | None, view: Mapping[str, Any]) -> Any:
        if provider is None:
            return None
        try:
            return provider(view)
        except Exception:  # noqa: BLE001 - providers never break the business flow
            logger.warning("%s raised; attribute omitted", name, exc_info=True)
            return None

    def _regex_provider(self, name: str, pattern: str | None) -> AttributeValueProvider | None:
        if pattern is None:
            return None

        def provider(view: Mapping[str, Any]) -> str | None:
            for value in view.values():
                if not isinstance(value, str):
                    continue
                match = re.search(pattern, value)
                if match is not None:
                    return match.group(1) if match.groups() else match.group(0)
            return None

        return provider

    def invoke_task_type_provider(self, view: Mapping[str, Any]) -> str | None:
        provider = self._regex_provider("task_type_regex", self.task_type_regex)
        result = self._invoke("task_type_provider", provider, view)
        return result if isinstance(result, str) else None

    def invoke_notification_topic_provider(self, view: Mapping[str, Any]) -> str | None:
        provider = self._regex_provider("notification_topic_regex", self.notification_topic_regex)
        result = self._invoke("notification_topic_provider", provider, view)
        return result if isinstance(result, str) else None

    def invoke_authorization_provider(self, view: Mapping[str, Any]) -> dict[str, str] | None:
        provider = self._regex_provider(
            "authorization_policy_operation_type_regex", self.authorization_policy_operation_type_regex
        )
        result = self._invoke("authorization_provider", provider, view)
        if isinstance(result, str):
            # Convention: the operation type may carry a trailing parenthetical
            # annotation (e.g. "query（必填）" / "query (required)") - strip any
            # full-width OR ASCII trailing parenthetical before use.
            cleaned = re.sub(r"[（(][^）)]*[）)]\s*$", "", result).strip()
            return {ATTR_AUTHORIZATION_POLICY_OPERATION_TYPE: cleaned} if cleaned else None
        return None
