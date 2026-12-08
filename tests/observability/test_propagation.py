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

from __future__ import annotations

import pytest
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanContext, TraceFlags

from a2a_t.observability.propagation import TRACEPARENT_HEADER, extract_trace_context, inject_traceparent


@pytest.fixture()
def tracer_provider() -> TracerProvider:
    trace.set_tracer_provider(TracerProvider())
    return trace.get_tracer_provider()


def test_roundtrip_inject_extract(tracer_provider: TracerProvider) -> None:
    headers: dict[str, str] = {}
    with trace.get_tracer("t").start_as_current_span("root") as span:
        inject_traceparent(headers)
    assert headers[TRACEPARENT_HEADER].startswith("00-")
    assert format(span.get_span_context().trace_id, "032x") in headers[TRACEPARENT_HEADER]

    token = otel_context.attach(extract_trace_context(headers))
    try:
        with trace.get_tracer("t").start_as_current_span("child") as child:
            assert child.get_span_context().trace_id == span.get_span_context().trace_id
            assert child.parent is not None
            assert child.parent.span_id == span.get_span_context().span_id
    finally:
        otel_context.detach(token)


def test_extract_missing_returns_none() -> None:
    assert extract_trace_context({"other": "x"}) is None


def test_extract_case_insensitive() -> None:
    headers = {"TraceParent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"}
    assert extract_trace_context(headers) is not None


def test_noop_when_disabled(tracer_provider: TracerProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    from a2a_t.observability import _otel_compat

    monkeypatch.setattr(_otel_compat, "_ENABLED", False)
    headers: dict[str, str] = {}
    inject_traceparent(headers)
    assert headers == {}
    assert extract_trace_context({TRACEPARENT_HEADER: "00-x-y-01"}) is None


def test_extract_invalid_traceparent_returns_none(tracer_provider: TracerProvider) -> None:
    assert extract_trace_context({"traceparent": "garbage"}) is None


def _sc(sampled: bool) -> SpanContext:
    return SpanContext(trace_id=0xABCDEF0123456789ABCDEF0123456789, span_id=0x1234567890ABCDEF,
                       is_remote=False, trace_flags=TraceFlags(0x01 if sampled else 0x00))


class TestSpanContextFromTraceparent:
    def test_valid(self):
        from a2a_t.observability.propagation import span_context_from_traceparent
        tp = "00-abcdef0123456789abcdef0123456789-1234567890abcdef-01"
        sc = span_context_from_traceparent(tp)
        assert sc is not None
        assert sc.trace_id == 0xABCDEF0123456789ABCDEF0123456789
        assert sc.span_id == 0x1234567890ABCDEF
        assert sc.is_remote is True
        assert sc.trace_flags.sampled is True

    @pytest.mark.parametrize("bad", [
        "", "not-a-traceparent",
        "00-abcdef0123456789abcdef0123456789-1234567890abcdef",          # 段数不足
        "01-abcdef0123456789abcdef0123456789-1234567890abcdef-01",       # 版本非 00
        "ff-abcdef0123456789abcdef0123456789-1234567890abcdef-01",       # ff 非法
        "00-00000000000000000000000000000000-1234567890abcdef-01",       # 全零 trace id
        "00-abcdef0123456789abcdef0123456789-0000000000000000-01",       # 全零 span id
        "00-abcdef0123456789abcdef01234567zz-1234567890abcdef-01",       # 非十六进制
    ])
    def test_invalid_returns_none(self, bad):
        from a2a_t.observability.propagation import span_context_from_traceparent
        assert span_context_from_traceparent(bad) is None


class TestTraceparentRoundTrip:
    @pytest.mark.parametrize("sampled", [True, False])
    def test_flags_preserved(self, sampled):
        from a2a_t.observability.propagation import (
            span_context_from_traceparent,
            traceparent_from_span_context,
        )
        tp = traceparent_from_span_context(_sc(sampled))
        assert tp is not None
        assert tp.endswith("-01" if sampled else "-00")   # flags 不硬编码
        back = span_context_from_traceparent(tp)
        assert back.trace_id == _sc(sampled).trace_id
        assert back.trace_flags.sampled == sampled


class TestContextFromTraceparent:
    def test_yields_working_parent(self, tracer_provider: TracerProvider):
        # context_from_traceparent 的产物可直接当 start_span 的 parent
        # (needs the fixture: tests/observability/conftest.py resets the OTel
        # tracer-provider global before every test)
        from opentelemetry import trace as otel_trace

        from a2a_t.observability.propagation import context_from_traceparent, traceparent_from_span_context
        tp = traceparent_from_span_context(_sc(True))
        ctx = context_from_traceparent(tp)
        assert ctx is not None
        child = otel_trace.get_tracer("t").start_span("child", context=ctx)
        assert child.parent is not None
        assert child.parent.span_id == _sc(True).span_id

    def test_invalid_returns_none(self):
        from a2a_t.observability.propagation import context_from_traceparent
        assert context_from_traceparent("garbage") is None
