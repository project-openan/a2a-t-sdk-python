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

"""W3C TraceContext propagation helpers built on the opentelemetry-api default propagator."""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from typing import TYPE_CHECKING, Any, cast

from a2a_t.observability import _otel_compat

if TYPE_CHECKING:
    from opentelemetry.context import Context
    from opentelemetry.trace import SpanContext

TRACEPARENT_HEADER = "traceparent"


def inject_traceparent(headers: MutableMapping[str, str], *, context: Any | None = None) -> None:
    """Inject traceparent of the current (or given) context into headers; NoOp when disabled."""
    if not _otel_compat.is_enabled():
        return
    from opentelemetry.propagate import inject

    try:
        if context is None:
            inject(headers)
        else:
            inject(headers, context=context)
    except Exception:  # noqa: BLE001
        pass


def extract_trace_context(headers: Mapping[str, str]) -> Any | None:
    """Extract an opaque OTel Context from headers (case-insensitive); None when absent."""
    if not _otel_compat.is_enabled():
        return None
    from opentelemetry.propagate import extract

    try:
        lowered = {str(k).lower(): str(v) for k, v in headers.items()}
        context = extract(carrier=lowered)
    except Exception:  # noqa: BLE001
        return None
    span = _otel_compat.otel_trace.get_current_span(context)
    span_context = span.get_span_context()
    if span_context is None or not getattr(span_context, "is_valid", False):
        return None
    return context


_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def span_context_from_traceparent(traceparent: str) -> SpanContext | None:
    """Parse a W3C traceparent string into a SpanContext; None when invalid.

    严格校验：版本必须 00（ff 及未来版本保守拒绝）、分段长度、全零 ID、
    非十六进制字符——非法一律 None，不抛异常（spec §3.3）。
    """
    if not _otel_compat.is_enabled() or not isinstance(traceparent, str):
        return None
    match = _TRACEPARENT_RE.match(traceparent.strip())
    if match is None:
        return None
    trace_id = int(match.group(1), 16)
    span_id = int(match.group(2), 16)
    if trace_id == 0 or span_id == 0:
        return None
    from opentelemetry.trace import SpanContext, TraceFlags

    return SpanContext(trace_id=trace_id, span_id=span_id, is_remote=True,
                       trace_flags=TraceFlags(int(match.group(3), 16)))


def traceparent_from_span_context(span_context: Any) -> str | None:
    """Serialize a SpanContext to traceparent; flags take the ACTUAL trace_flags."""
    if not _otel_compat.is_enabled() or span_context is None:
        return None
    try:
        if not getattr(span_context, "is_valid", False):
            return None
        flags = "01" if span_context.trace_flags.sampled else "00"
        return (f"00-{_otel_compat.format_trace_id(span_context.trace_id)}"
                f"-{_otel_compat.format_span_id(span_context.span_id)}-{flags}")
    except Exception:  # noqa: BLE001
        return None


def context_from_traceparent(traceparent: str) -> Context | None:
    """Convenience: traceparent -> otel Context usable as start_span(context=...)."""
    if not _otel_compat.is_enabled():
        return None
    span_context = span_context_from_traceparent(traceparent)
    if span_context is None:
        return None
    from opentelemetry.trace import NonRecordingSpan, set_span_in_context

    return set_span_in_context(NonRecordingSpan(span_context))


def _coerce_parent_context(value: Any) -> Context | None:
    """Context | SpanContext | traceparent-str -> Context | None (invalid -> None)."""
    if value is None:
        return None
    from opentelemetry.trace import SpanContext as OTelSpanContext

    if isinstance(value, str):
        return context_from_traceparent(value)
    if isinstance(value, OTelSpanContext):
        from opentelemetry.trace import NonRecordingSpan, set_span_in_context
        return set_span_in_context(NonRecordingSpan(value))
    return cast("Context", value)  # 已是 Context（或鸭子等价物）：原样
