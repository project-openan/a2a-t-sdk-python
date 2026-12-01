"""wrap_client + instrument_httpx integration helpers (spec A2 + D2)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from a2a_t.observability.client.transport_decorator import A2ATClientTransportDecorator
from a2a_t.observability.config import A2ATObservabilityConfig
from a2a_t.observability.integration import instrument_httpx, wrap_client
from tests.observability.stubs import FakeClientTransport


@pytest.fixture()
def exporter() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    trace.set_tracer_provider(TracerProvider())
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


# --------------------------------------------------------------------------------------
# A2: wrap_client — 已构造 a2a-sdk client 的一行接入
# --------------------------------------------------------------------------------------


class TestWrapClient:
    def test_wraps_transport_in_place(self) -> None:
        """A2: client._transport 原位替换为装饰器；client 本身原样返回。"""
        transport = FakeClientTransport()
        client = SimpleNamespace(_transport=transport)

        returned = wrap_client(client)

        assert returned is client
        assert isinstance(client._transport, A2ATClientTransportDecorator)
        assert client._transport._inner is transport

    def test_config_forwarded(self) -> None:
        """A2: 显式 config 透传给装饰器。"""
        config = A2ATObservabilityConfig(trace_enabled=False)
        client = SimpleNamespace(_transport=FakeClientTransport())

        wrap_client(client, config=config)

        assert client._transport._config is config

    def test_idempotent_no_double_wrap(self) -> None:
        """A2: 重复 wrap 幂等——已包装的 transport 原样返回，不叠层。"""
        client = SimpleNamespace(_transport=FakeClientTransport())
        wrap_client(client)
        decorator = client._transport

        wrap_client(client)

        assert client._transport is decorator
        assert not isinstance(decorator._inner, A2ATClientTransportDecorator)

    def test_no_transport_returned_as_is_with_debug_log(self, caplog: pytest.LogCaptureFixture) -> None:
        """A2: 无 _transport → 原样返回 + DEBUG 日志（不抛异常）。"""
        client = SimpleNamespace()
        with caplog.at_level(logging.DEBUG, logger="a2at.observability"):
            returned = wrap_client(client)
        assert returned is client
        assert any("wrap_client" in record.getMessage() for record in caplog.records)


# --------------------------------------------------------------------------------------
# D2: instrument_httpx — 任意 httpx.AsyncClient 的出站 traceparent 注入
# --------------------------------------------------------------------------------------


class TestInstrumentHttpx:
    def test_installs_request_hook_and_idempotent(self) -> None:
        """D2: 装上 request hook；二次调用幂等。"""
        import httpx

        client = httpx.AsyncClient(event_hooks={"request": []})

        returned = instrument_httpx(client)

        assert returned is client
        hooks = client._event_hooks["request"]
        assert len(hooks) == 1
        assert getattr(hooks[0], "_a2at_httpx_hook", False) is True

        instrument_httpx(client)

        assert len(client._event_hooks["request"]) == 1

    def test_preserves_existing_hooks(self) -> None:
        """D2: 已有 event_hooks 保留（追加不替换）。"""
        import httpx

        async def existing_hook(request: Any) -> None:
            pass

        client = httpx.AsyncClient(event_hooks={"request": [existing_hook]})

        instrument_httpx(client)

        hooks = client._event_hooks["request"]
        assert len(hooks) == 2
        assert hooks[0] is existing_hook

    def test_duck_typed_client_without_httpx(self) -> None:
        """D2: 鸭子类型——_event_hooks 形状即可安装，无需 httpx 类型。"""
        client = SimpleNamespace(_event_hooks={"request": []})

        instrument_httpx(client)

        assert len(client._event_hooks["request"]) == 1

    def test_no_event_hooks_returned_as_is(self, caplog: pytest.LogCaptureFixture) -> None:
        """D2: 无 _event_hooks（非 httpx 形状）→ 原样返回 + DEBUG，不抛。"""
        client = SimpleNamespace()
        with caplog.at_level(logging.DEBUG, logger="a2at.observability"):
            returned = instrument_httpx(client)
        assert returned is client

    async def test_injects_traceparent_under_active_span(self, exporter: InMemorySpanExporter) -> None:
        """D2: 活跃 span 时出站请求头写入当前 span 的 traceparent。"""
        import httpx

        client = httpx.AsyncClient(event_hooks={"request": []})
        instrument_httpx(client)
        hook = client._event_hooks["request"][0]

        with trace.get_tracer("t").start_as_current_span("s") as span:
            req = httpx.Request("POST", "https://example.com/a2a", headers={})
            await hook(req)
            assert "traceparent" in req.headers
            expected_span_id = f"{span.get_span_context().span_id:016x}"
            assert req.headers["traceparent"].split("-")[2] == expected_span_id

    async def test_no_injection_without_active_span(self) -> None:
        """D2: 无活跃 span → 头不注入（原样）。"""
        import httpx

        client = httpx.AsyncClient(event_hooks={"request": []})
        instrument_httpx(client)
        hook = client._event_hooks["request"][0]

        req = httpx.Request("POST", "https://example.com/a2a", headers={})
        await hook(req)
        assert "traceparent" not in req.headers

    async def test_never_overwrites_existing_traceparent(self, exporter: InMemorySpanExporter) -> None:
        """D2: 已有 traceparent 不覆盖（须在 span 激活期间验证，守卫才真正被测到）。"""
        import httpx

        client = httpx.AsyncClient(event_hooks={"request": []})
        instrument_httpx(client)
        hook = client._event_hooks["request"][0]
        existing = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"

        with trace.get_tracer("t").start_as_current_span("s"):
            req = httpx.Request("POST", "https://example.com/a2a", headers={"traceparent": existing})
            await hook(req)
            assert req.headers["traceparent"] == existing  # 未变

    async def test_custom_header_name(self, exporter: InMemorySpanExporter) -> None:
        """D2: header_name 可定制——注入到指定头，不碰默认 traceparent。"""
        import httpx

        client = httpx.AsyncClient(event_hooks={"request": []})
        instrument_httpx(client, header_name="x-a2at-trace")
        hook = client._event_hooks["request"][0]

        with trace.get_tracer("t").start_as_current_span("s"):
            req = httpx.Request("POST", "https://example.com/a2a", headers={})
            await hook(req)
            assert "x-a2at-trace" in req.headers
            assert "traceparent" not in req.headers
