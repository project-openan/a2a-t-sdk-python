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

import importlib
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider


@pytest.fixture(autouse=True)
def _reset_setup_module_globals() -> Iterator[None]:
    """Reset setup.py module globals before and after each test.

    Named differently from the conftest fixture (same-name would SHADOW it for
    every test in this file, silently dropping the registry/OTel-API resets).
    """
    import opentelemetry.metrics as metrics_api
    import opentelemetry.trace as trace_api
    from opentelemetry.metrics._internal import (
        _METER_PROVIDER_SET_ONCE,
    )

    trace_api._TRACER_PROVIDER = None
    metrics_api._METER_PROVIDER = None
    metrics_api._METER_PROVIDER_SET_ONCE = None  # type: ignore[assignment]
    for lock in (getattr(trace_api, "_TRACER_PROVIDER_SET_ONCE", None), _METER_PROVIDER_SET_ONCE):
        if lock is not None and hasattr(lock, "_set"):
            lock._set = False  # type: ignore[attr-defined]
        if lock is not None and hasattr(lock, "_done"):
            lock._done = False  # type: ignore[attr-defined]
    # v3: the package attr "setup" is the exported setup() function (spec §5.1),
    # shadowing the submodule name — importlib.import_module always yields the module.
    setup_module = importlib.import_module("a2a_t.observability.setup")

    setup_module._otel_configured = False
    yield
    setup_module._otel_configured = False


def test_setup_creates_providers_with_console(monkeypatch) -> None:
    import io

    from opentelemetry.sdk._logs.export import ConsoleLogExporter
    from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
    from opentelemetry.sdk.trace.export import ConsoleSpanExporter

    from a2a_t.observability.setup import is_otel_configured, setup

    # Console exporters write to an in-memory sink instead of stdout: a REAL
    # stdout-bound console provider flushes at interpreter shutdown when pytest's
    # stdout is already closed ("ValueError: I/O operation on closed file" noise).
    sink = io.StringIO()
    setup_module = importlib.import_module("a2a_t.observability.setup")
    monkeypatch.setattr(
        setup_module,
        "_build_console_exporters",
        lambda: (ConsoleSpanExporter(out=sink), ConsoleMetricExporter(out=sink), ConsoleLogExporter(out=sink)),
    )

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    setup()
    assert is_otel_configured() is True
    # Provider is set (not proxy)
    from opentelemetry.sdk.trace import TracerProvider as SDKProvider

    assert isinstance(trace.get_tracer_provider(), SDKProvider)


def test_setup_console_exporter_opt_out(monkeypatch) -> None:
    """A2AT_CONSOLE_EXPORTER=false + no endpoint → signals stay NoOp (no stdout
    console provider), setup still marks configured to avoid repeated attempts."""
    from a2a_t.observability.setup import is_otel_configured, setup

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv("A2AT_CONSOLE_EXPORTER", "false")
    setup()
    assert is_otel_configured() is True
    # Provider NOT replaced: the ProxyTracerProvider remains (NoOp behavior)
    from opentelemetry.trace import ProxyTracerProvider

    assert isinstance(trace.get_tracer_provider(), ProxyTracerProvider)


def test_setup_respects_existing_provider(monkeypatch) -> None:
    from a2a_t.observability.setup import is_otel_configured, setup

    # Pre-set a provider → setup should not override
    trace.set_tracer_provider(TracerProvider())
    setup()
    assert is_otel_configured() is False  # not configured by us


def test_setup_idempotent() -> None:
    from a2a_t.observability.setup import is_otel_configured, setup

    setup()
    assert is_otel_configured() is True
    setup()  # second call: no-op
    assert is_otel_configured() is True


def test_setup_with_otlp_endpoint(monkeypatch) -> None:
    from a2a_t.observability.setup import is_otel_configured, setup

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4317")
    setup()
    assert is_otel_configured() is True


def test_setup_per_signal_disabled(monkeypatch) -> None:
    import a2a_t.observability._otel_compat as compat
    from a2a_t.observability.setup import setup

    monkeypatch.setattr(compat, "_ENABLED", True)
    monkeypatch.setattr(compat, "_TRACE_ENABLED", False)
    monkeypatch.setattr(compat, "_METRIC_ENABLED", False)
    monkeypatch.setattr(compat, "_LOG_ENABLED", False)
    setup()  # should not crash even with all signals off


def test_setup_sdk_missing_no_crash(monkeypatch) -> None:
    """api-without-sdk: _do_setup must not raise; warning once; not configured."""
    import a2a_t.observability.setup  # noqa: F401 - ensures submodule is loaded
    from a2a_t.observability.setup import _sdk_available, is_otel_configured, setup

    # import a.b as c prefers the (function) package attribute; import_module has the module.
    setup_module = importlib.import_module("a2a_t.observability.setup")

    # Simulate sdk missing by caching False
    monkeypatch.setattr(setup_module, "_SDK_AVAILABLE", False)
    setup()  # must not raise
    assert is_otel_configured() is False
    assert _sdk_available() is False  # cached


# --------------------------------------------------------------------------------------
# v3 fix wave: A2ATObservabilityConfig exporter/resource wiring
# --------------------------------------------------------------------------------------


def test_ensure_otel_configured_honors_explicit_config(monkeypatch) -> None:
    """A config-provided ensure call forwards endpoint/protocol/service_name/otlp_headers to _do_setup."""
    from a2a_t.observability.config import A2ATObservabilityConfig
    from a2a_t.observability.setup import ensure_otel_configured

    # import a.b as c prefers the (function) package attribute; import_module has the module.
    setup_module = importlib.import_module("a2a_t.observability.setup")
    captured = {}
    monkeypatch.setattr(setup_module, "_do_setup", lambda **kwargs: captured.update(kwargs))

    ensure_otel_configured(
        config=A2ATObservabilityConfig(endpoint="http://test:4317", protocol="http/protobuf", service_name="svc")
    )

    assert captured == {
        "endpoint": "http://test:4317",
        "protocol": "http/protobuf",
        "service_name": "svc",
        "headers": None,
        "sampler": None,
        "scope_allowlist": None,
    }


def test_ensure_otel_configured_without_config_keeps_env_behavior(monkeypatch) -> None:
    """The env-only call path stays unchanged (no kwargs forwarded)."""
    from a2a_t.observability.setup import ensure_otel_configured

    setup_module = importlib.import_module("a2a_t.observability.setup")
    captured = {}
    monkeypatch.setattr(setup_module, "_do_setup", lambda **kwargs: captured.update(kwargs))

    ensure_otel_configured()

    assert captured == {}


def test_ensure_otel_configured_idempotent_with_config(monkeypatch) -> None:
    """Once configured, later ensure calls (with or without config) stay no-ops."""
    from a2a_t.observability.config import A2ATObservabilityConfig
    from a2a_t.observability.setup import ensure_otel_configured

    setup_module = importlib.import_module("a2a_t.observability.setup")
    calls = []
    monkeypatch.setattr(setup_module, "_do_setup", lambda **kwargs: calls.append(kwargs))

    ensure_otel_configured()
    setup_module._otel_configured = True
    ensure_otel_configured(config=A2ATObservabilityConfig(endpoint="http://test:4317"))

    assert len(calls) == 1


async def test_handler_decorator_passes_config_to_setup(monkeypatch) -> None:
    """Decorator construction with explicit config → setup resolves that endpoint (not env)."""
    from a2a_t.observability.config import A2ATObservabilityConfig
    from a2a_t.observability.server.handler_decorator import A2ATRequestHandlerDecorator
    from a2a_t.observability.setup import is_otel_configured
    from tests.observability.stubs import FakeServerCallContext, make_send_request

    # import a.b as c prefers the (function) package attribute; import_module has the module.
    setup_module = importlib.import_module("a2a_t.observability.setup")
    captured = {}

    def spy_build_exporters(endpoint, protocol, headers=None):
        captured["endpoint"] = endpoint
        captured["protocol"] = protocol
        # Console exporters: the fake endpoint must never actually dial the network.
        return setup_module._build_console_exporters()

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setattr(setup_module, "_build_exporters", spy_build_exporters)

    class Inner:
        async def on_message_send(self, params, context):
            return "ok"

    decorator = A2ATRequestHandlerDecorator(Inner(), config=A2ATObservabilityConfig(endpoint="http://test:4317"))

    result = await decorator.on_message_send(
        make_send_request({}, task_id="T1", context_id="C1"), FakeServerCallContext()
    )

    assert result == "ok"
    assert captured["endpoint"] == "http://test:4317"
    assert captured["protocol"] == "grpc"
    assert is_otel_configured() is True


# --------------------------------------------------------------------------------------
# v3 fix wave: Resource attributes (agent.role + real SDK service.version)
# --------------------------------------------------------------------------------------


def test_resource_uses_sdk_version_and_agent_role(monkeypatch) -> None:
    from a2a_t import __version__

    setup_module = importlib.import_module("a2a_t.observability.setup")

    monkeypatch.setenv("A2AT_AGENT_ROLE", "client")
    attrs = dict(setup_module._build_resource("svc").attributes)

    assert attrs["service.version"] == __version__
    assert attrs["agent.role"] == "client"


def test_resource_omits_agent_role_when_unset(monkeypatch) -> None:
    """No A2AT_AGENT_ROLE env → the attribute is omitted entirely (no default)."""
    setup_module = importlib.import_module("a2a_t.observability.setup")

    monkeypatch.delenv("A2AT_AGENT_ROLE", raising=False)
    attrs = dict(setup_module._build_resource("svc").attributes)

    assert "agent.role" not in attrs


# --------------------------------------------------------------------------------------
# M5: config 路径的协议归一（别名/大小写/非法值不得静默走 gRPC）
# --------------------------------------------------------------------------------------


def test_config_protocol_alias_and_case_normalized(monkeypatch) -> None:
    """M5: A2AT_EXPORTER_PROTOCOL=http（别名）/ HTTP（大写）经 config 路径必须归一为
    http/protobuf——旧行为下 config 值恒非空使 get_protocol() 成为死代码，别名静默
    走 gRPC（gRPC 拨 HTTP 端口只会得到难排查的连接错误）。"""
    from a2a_t.observability.config import A2ATObservabilityConfig

    setup_module = importlib.import_module("a2a_t.observability.setup")
    calls: list[tuple[str, str]] = []

    def fake_http(endpoint: str, headers=None):
        calls.append(("http", endpoint))
        return None, None, None

    def fake_grpc(endpoint: str, headers=None):
        calls.append(("grpc", endpoint))
        return None, None, None

    monkeypatch.setattr(setup_module, "_build_http_exporters", fake_http)
    monkeypatch.setattr(setup_module, "_build_grpc_exporters", fake_grpc)

    for raw in ("http", "HTTP", "Http/Protobuf", "http/protobuf"):
        calls.clear()
        setup_module._otel_configured = False
        config = A2ATObservabilityConfig(endpoint="http://collector:4318", protocol=raw)
        setup_module.ensure_otel_configured(config)
        assert calls == [("http", "http://collector:4318")], raw


def test_config_protocol_invalid_falls_back_to_grpc_with_warning(monkeypatch, caplog) -> None:
    """M5: 非法协议值经 config 路径回退 grpc 并告警（不再静默）。"""
    from a2a_t.observability.config import A2ATObservabilityConfig

    setup_module = importlib.import_module("a2a_t.observability.setup")
    calls: list[str] = []

    def fake_http(endpoint: str, headers=None):
        calls.append("http")
        return None, None, None

    def fake_grpc(endpoint: str, headers=None):
        calls.append("grpc")
        return None, None, None

    monkeypatch.setattr(setup_module, "_build_http_exporters", fake_http)
    monkeypatch.setattr(setup_module, "_build_grpc_exporters", fake_grpc)

    with caplog.at_level(logging.WARNING, logger="a2at.observability"):
        config = A2ATObservabilityConfig(endpoint="http://collector:4317", protocol="thrift")
        setup_module.ensure_otel_configured(config)

    assert calls == ["grpc"]
    assert any("thrift" in record.message for record in caplog.records)


def test_get_protocol_otel_env_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """E2: 协议 env 优先级 A2AT_EXPORTER_PROTOCOL > OTEL_EXPORTER_OTLP_PROTOCOL（标准
    OTel 变量）> 默认 grpc——A2AT 变量未设时不再忽略标准 OTel 配置。"""
    from a2a_t.observability.setup import get_protocol

    monkeypatch.delenv("A2AT_EXPORTER_PROTOCOL", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    assert get_protocol() == "http/protobuf"

    # A2AT 专属变量优先于标准 OTel 变量
    monkeypatch.setenv("A2AT_EXPORTER_PROTOCOL", "grpc")
    assert get_protocol() == "grpc"

    # 两者皆未设 → 默认 grpc
    monkeypatch.delenv("A2AT_EXPORTER_PROTOCOL", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_PROTOCOL", raising=False)
    assert get_protocol() == "grpc"


# --------------------------------------------------------------------------------------
# E1+E2: otlp_headers wiring (explicit config > env > None) + setup(protocol=...)
# --------------------------------------------------------------------------------------


def test_setup_with_protocol_param(monkeypatch) -> None:
    """E2: setup(protocol=...) is forwarded to _build_exporters, overriding the env default."""
    from a2a_t.observability import setup

    setup_module = importlib.import_module("a2a_t.observability.setup")
    captured = {}

    def spy(endpoint, protocol, headers=None):
        captured["protocol"] = protocol
        return None, None, None

    monkeypatch.setattr(setup_module, "_build_exporters", spy)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv("A2AT_EXPORTER_PROTOCOL", "grpc")

    setup(protocol="http/protobuf")
    assert captured["protocol"] == "http/protobuf"


def test_otlp_headers_explicit_config_forwarded_to_all_protocols(monkeypatch) -> None:
    """E1: config.otlp_headers reach both the http and the grpc exporter builders."""
    from a2a_t.observability.config import A2ATObservabilityConfig

    setup_module = importlib.import_module("a2a_t.observability.setup")
    captured = {}

    def fake_http(endpoint, headers=None):
        captured["http"] = headers
        return None, None, None

    def fake_grpc(endpoint, headers=None):
        captured["grpc"] = headers
        return None, None, None

    monkeypatch.setattr(setup_module, "_build_http_exporters", fake_http)
    monkeypatch.setattr(setup_module, "_build_grpc_exporters", fake_grpc)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS", raising=False)

    secret = {"Authorization": "Bearer sk-secret"}
    config = A2ATObservabilityConfig(
        endpoint="http://collector:4318", protocol="http/protobuf", otlp_headers=secret
    )
    setup_module.ensure_otel_configured(config)
    assert captured["http"] == secret

    setup_module._otel_configured = False
    config = A2ATObservabilityConfig(endpoint="http://collector:4317", protocol="grpc", otlp_headers=secret)
    setup_module.ensure_otel_configured(config)
    assert captured["grpc"] == secret


def test_otlp_headers_env_fallback(monkeypatch) -> None:
    """E1: OTEL_EXPORTER_OTLP_HEADERS is honored when the config field is unset."""
    from a2a_t.observability.config import A2ATObservabilityConfig

    setup_module = importlib.import_module("a2a_t.observability.setup")
    captured = {}

    def fake_http(endpoint, headers=None):
        captured["http"] = headers
        return None, None, None

    monkeypatch.setattr(setup_module, "_build_http_exporters", fake_http)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer env-token,X-Tenant=acme")

    config = A2ATObservabilityConfig(endpoint="http://collector:4318", protocol="http/protobuf")
    setup_module.ensure_otel_configured(config)
    assert captured["http"] == {"Authorization": "Bearer env-token", "X-Tenant": "acme"}


def test_otlp_headers_explicit_beats_env(monkeypatch) -> None:
    """E1: explicit config headers win over OTEL_EXPORTER_OTLP_HEADERS."""
    from a2a_t.observability.config import A2ATObservabilityConfig

    setup_module = importlib.import_module("a2a_t.observability.setup")
    captured = {}

    def fake_http(endpoint, headers=None):
        captured["http"] = headers
        return None, None, None

    monkeypatch.setattr(setup_module, "_build_http_exporters", fake_http)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer env-token")

    config = A2ATObservabilityConfig(
        endpoint="http://collector:4318",
        protocol="http/protobuf",
        otlp_headers={"Authorization": "Bearer cfg-token"},
    )
    setup_module.ensure_otel_configured(config)
    assert captured["http"] == {"Authorization": "Bearer cfg-token"}


def test_http_exporters_receive_headers_on_all_three_signals() -> None:
    """E1: real OTLP http exporters — trace/metric/log constructors all get the headers.

    Skipped when the OTLP http exporter package is absent (CI default sync
    has only the dev group; the exporters live in the observability extra).
    """
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    setup_module = importlib.import_module("a2a_t.observability.setup")

    exporters = setup_module._build_http_exporters(
        "http://collector:4318", headers={"Authorization": "Bearer x"}
    )
    assert len(exporters) == 3
    for exporter in exporters:
        assert dict(getattr(exporter, "_headers", None) or {}) == {"Authorization": "Bearer x"}


def _setup_with_console_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the real ``setup()`` with Console exporters bound to an in-memory sink.

    Console exporters must not write to real stdout: a stdout-bound console
    provider flushes at interpreter shutdown when pytest's stdout is already
    closed ("ValueError: I/O operation on closed file" noise). Mirrors
    ``test_setup_creates_providers_with_console``.
    """
    import io

    from opentelemetry.sdk._logs.export import ConsoleLogExporter
    from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
    from opentelemetry.sdk.trace.export import ConsoleSpanExporter

    from a2a_t.observability import setup

    sink = io.StringIO()
    setup_module = importlib.import_module("a2a_t.observability.setup")
    monkeypatch.setattr(
        setup_module,
        "_build_console_exporters",
        lambda: (ConsoleSpanExporter(out=sink), ConsoleMetricExporter(out=sink), ConsoleLogExporter(out=sink)),
    )

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    setup()


# --------------------------------------------------------------------------------------
# E4: otel_status diagnostics (not_installed / skipped / configured)
# --------------------------------------------------------------------------------------


def test_otel_status_not_yet_configured() -> None:
    """E4: OTel installed, nobody configured anything → 'not yet configured', owner 'none'."""
    from a2a_t.observability.setup import OtelStatus, otel_status

    status = otel_status()
    assert isinstance(status, OtelStatus)
    assert status.configured is False
    assert status.provider_owner == "none"
    assert status.reason == "not yet configured"


def test_otel_status_configured_after_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """E4: after SDK auto-config → configured=True, provider_owner='sdk'."""
    from a2a_t.observability.setup import otel_status

    _setup_with_console_sink(monkeypatch)
    status = otel_status()
    assert status.configured is True
    assert status.provider_owner == "sdk"
    assert status.reason == "sdk auto-configured"


def test_otel_status_user_provider_detected() -> None:
    """E4: user-installed TracerProvider (auto-config skipped) → provider_owner='user'."""
    from a2a_t.observability.setup import otel_status

    trace.set_tracer_provider(TracerProvider())
    status = otel_status()
    assert status.configured is False
    assert status.provider_owner == "user"
    assert status.reason == "user-installed provider detected; auto-config skipped"


def test_otel_status_otel_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """E4: OTel absent → configured=False, provider_owner='none'."""
    import a2a_t.observability._otel_compat as compat
    from a2a_t.observability.setup import otel_status

    monkeypatch.setattr(compat, "otel_installed", False)
    status = otel_status()
    assert status.configured is False
    assert status.provider_owner == "none"
    assert status.reason == "opentelemetry not installed"


# --------------------------------------------------------------------------------------
# E3: flush/shutdown lifecycle (SDK-installed providers only; idempotent)
# --------------------------------------------------------------------------------------


class _FlushSpy:
    """Wrap a provider's ``force_flush``, recording the timeout it was called with."""

    def __init__(self, provider: object) -> None:
        self._original = provider.force_flush  # type: ignore[attr-defined]
        self.calls: list[int | None] = []

    def __call__(self, timeout_millis: int | None = None) -> object:
        self.calls.append(timeout_millis)
        return self._original(timeout_millis=timeout_millis)


class _ShutdownSpy:
    """Wrap a provider's ``shutdown``, counting invocations (call-through)."""

    def __init__(self, provider: object) -> None:
        self._original = provider.shutdown  # type: ignore[attr-defined]
        self.calls = 0

    def __call__(self) -> object:
        self.calls += 1
        return self._original()


def test_flush_force_flushes_all_sdk_installed_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """E3: flush() force-flushes every SDK-installed provider (trace/meter/log), millis-converted."""
    _setup_with_console_sink(monkeypatch)
    setup_module = importlib.import_module("a2a_t.observability.setup")
    from a2a_t.observability.setup import flush

    installed = list(setup_module._INSTALLED_PROVIDERS)
    assert len(installed) == 3  # trace + meter + log

    spies: list[_FlushSpy] = []
    for provider in installed:
        spy = _FlushSpy(provider)
        monkeypatch.setattr(provider, "force_flush", spy)
        spies.append(spy)

    flush(timeout_seconds=3)
    assert [spy.calls for spy in spies] == [[3000], [3000], [3000]]


def test_flush_noop_without_sdk_providers_and_user_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """E3: with no SDK-installed providers flush() is a no-op; a user provider is never flushed."""
    from a2a_t.observability.setup import flush

    user_tp = TracerProvider()
    spy = _FlushSpy(user_tp)
    monkeypatch.setattr(user_tp, "force_flush", spy)
    trace.set_tracer_provider(user_tp)

    flush(timeout_seconds=1)

    assert spy.calls == []


def test_shutdown_closes_each_provider_once_and_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """E3: shutdown() closes every SDK-installed provider exactly once; second call is a no-op."""
    _setup_with_console_sink(monkeypatch)
    setup_module = importlib.import_module("a2a_t.observability.setup")
    from a2a_t.observability.setup import shutdown

    spies: list[_ShutdownSpy] = []
    for provider in list(setup_module._INSTALLED_PROVIDERS):
        spy = _ShutdownSpy(provider)
        monkeypatch.setattr(provider, "shutdown", spy)
        spies.append(spy)

    shutdown()
    assert [spy.calls for spy in spies] == [1, 1, 1]
    assert setup_module._INSTALLED_PROVIDERS == []

    shutdown()  # idempotent: registry already empty → nothing closed a second time
    assert [spy.calls for spy in spies] == [1, 1, 1]


def test_shutdown_leaves_user_provider_functional() -> None:
    """E3: shutdown() never touches a user-installed TracerProvider — it keeps exporting."""
    import io

    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

    from a2a_t.observability.setup import shutdown

    sink = io.StringIO()
    user_tp = TracerProvider()
    user_tp.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter(out=sink)))
    trace.set_tracer_provider(user_tp)  # also makes SDK auto-config skip

    shutdown()
    shutdown()  # idempotent

    with user_tp.get_tracer("user").start_as_current_span("user-span") as span:
        span.set_attribute("user.alive", "yes")
    assert user_tp.force_flush() is True  # a shut-down provider flushes to False and drops spans
    assert "user-span" in sink.getvalue()


def test_grpc_exporters_receive_headers_on_all_three_signals() -> None:
    """E1: real OTLP grpc exporters — trace/metric/log constructors all get the headers.

    Skipped when the OTLP grpc exporter package is absent (CI default sync
    has only the dev group; the exporters live in the observability extra).
    """
    pytest.importorskip("opentelemetry.exporter.otlp.proto.grpc.trace_exporter")
    setup_module = importlib.import_module("a2a_t.observability.setup")

    exporters = setup_module._build_grpc_exporters(
        "http://collector:4317", headers={"Authorization": "Bearer x"}
    )
    assert len(exporters) == 3
    for exporter in exporters:
        assert dict(getattr(exporter, "_headers", None) or {}) == {"Authorization": "Bearer x"}


# --------------------------------------------------------------------------------------
# E5: console misconfig protection — endpoint + missing exporter package defaults to NoOp
# --------------------------------------------------------------------------------------


def _raise_import_error(endpoint, headers=None):
    """Stand-in for _build_http/_grpc_exporters simulating the missing OTLP exporter package."""
    raise ImportError("simulated missing otlp exporter package")


class _ConsoleExporterSpy:
    """Count ``_build_console_exporters`` calls; when taken, hand out sink-bound exporters.

    Real Console exporters bound to an in-memory sink (NOT stdout): a stdout-bound
    console provider flushes at interpreter shutdown when pytest's stdout is
    already closed ("ValueError: I/O operation on closed file" noise).
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import io

        from opentelemetry.sdk._logs.export import ConsoleLogExporter
        from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter

        setup_module = importlib.import_module("a2a_t.observability.setup")
        self.calls = 0
        sink = io.StringIO()

        def spy():
            self.calls += 1
            return (ConsoleSpanExporter(out=sink), ConsoleMetricExporter(out=sink), ConsoleLogExporter(out=sink))

        monkeypatch.setattr(setup_module, "_build_console_exporters", spy)


class TestConsoleMisconfig:
    def test_endpoint_with_missing_package_noop(self, monkeypatch, caplog) -> None:
        """E5: endpoint + missing exporter package + A2AT_CONSOLE_EXPORTER unset → NoOp.

        旧行为是静默退回 console（stdout 刷屏）；新默认是不装任何 exporter
        （ProxyTracerProvider 保留）+ WARNING 指明逃生门 A2AT_CONSOLE_EXPORTER=true。
        setup 仍标记 configured，避免反复重试。
        """
        setup_module = importlib.import_module("a2a_t.observability.setup")
        monkeypatch.setattr(setup_module, "_build_http_exporters", _raise_import_error)
        monkeypatch.setattr(setup_module, "_build_grpc_exporters", _raise_import_error)
        monkeypatch.delenv("A2AT_CONSOLE_EXPORTER", raising=False)
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4317")

        spy = _ConsoleExporterSpy(monkeypatch)

        with caplog.at_level(logging.WARNING, logger="a2at.observability"):
            setup_module.setup()

        assert spy.calls == 0  # console fallback NOT taken
        assert setup_module.is_otel_configured() is True
        assert setup_module.otel_status().configured is True
        from opentelemetry.trace import ProxyTracerProvider

        assert isinstance(trace.get_tracer_provider(), ProxyTracerProvider)  # NoOp providers
        assert setup_module._INSTALLED_PROVIDERS == []
        assert any("A2AT_CONSOLE_EXPORTER=true" in record.message for record in caplog.records)

    def test_endpoint_with_missing_package_console_escape(self, monkeypatch) -> None:
        """E5: 逃生门——同样误配置 + 显式 A2AT_CONSOLE_EXPORTER=true → 恢复旧行为（退回 console）。"""
        setup_module = importlib.import_module("a2a_t.observability.setup")
        monkeypatch.setattr(setup_module, "_build_http_exporters", _raise_import_error)
        monkeypatch.setattr(setup_module, "_build_grpc_exporters", _raise_import_error)
        monkeypatch.setenv("A2AT_CONSOLE_EXPORTER", "true")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4317")

        spy = _ConsoleExporterSpy(monkeypatch)
        setup_module.setup()

        assert spy.calls == 1  # old behavior restored
        assert setup_module.is_otel_configured() is True
        assert isinstance(trace.get_tracer_provider(), TracerProvider)
        assert len(setup_module._INSTALLED_PROVIDERS) == 3

    def test_no_endpoint_console_unchanged(self, monkeypatch) -> None:
        """E5: 无 endpoint（开发默认）→ console 照常（E5 只改 ImportError 分支，不碰这里）。"""
        setup_module = importlib.import_module("a2a_t.observability.setup")
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
        monkeypatch.delenv("A2AT_CONSOLE_EXPORTER", raising=False)

        spy = _ConsoleExporterSpy(monkeypatch)
        setup_module.setup()

        assert spy.calls == 1
        assert setup_module.is_otel_configured() is True
        assert isinstance(trace.get_tracer_provider(), TracerProvider)


# --------------------------------------------------------------------------------------
# E6: master switch off → all signals (LLM metric / negotiation metric / facade spans) no-op
# --------------------------------------------------------------------------------------


def _metric_points(reader, metric_name):
    """Collect the recorded data points of one metric name from an InMemoryMetricReader."""
    data = reader.get_metrics_data()
    if data is None:
        return []
    points = []
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == metric_name:
                    points.extend(metric.data.data_points)
    return points


def _install_metric_reader():
    from opentelemetry import metrics as metrics_api
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    metrics_api.set_meter_provider(MeterProvider(metric_readers=[reader]))
    return reader


class TestMasterSwitchAllSignals:
    def test_master_off_llm_metric_noop(self, monkeypatch) -> None:
        """E6: _ENABLED=false → LLM token metric path records nothing（控制组：开→有样本）。"""
        from a2a_t.observability import _otel_compat
        from a2a_t.observability.llm_decorator import _METRIC_INSTRUMENTS, A2ATLLMClientDecorator
        from a2a_t.observability.llm_stash import clear_llm_usage

        class _Response:
            model = "test-model"
            usage = {"prompt_tokens": 11, "completion_tokens": 7}

        class _Inner:
            def structured(self, **kwargs):
                return _Response()

        reader = _install_metric_reader()
        _METRIC_INSTRUMENTS.clear()

        decorator = A2ATLLMClientDecorator(_Inner())
        try:
            monkeypatch.setattr(_otel_compat, "_ENABLED", False)
            response = decorator.structured(messages=[], json_schema={})
            assert response is not None  # 业务不受影响
            assert _metric_points(reader, "gen_ai.client.token.usage") == []

            # 控制组：同一调用在总开关打开时必须产生 2 个样本（input/output）
            monkeypatch.setattr(_otel_compat, "_ENABLED", True)
            decorator.structured(messages=[], json_schema={})
            assert len(_metric_points(reader, "gen_ai.client.token.usage")) == 2
        finally:
            clear_llm_usage()

    def test_master_off_negotiation_metric_noop(self, monkeypatch) -> None:
        """E6: _ENABLED=false → report_terminal_negotiation_rounds 不产生任何样本。"""
        from a2a_t.core.metadata import NegotiationContext, NegotiationPerformative
        from a2a_t.observability import _otel_compat
        from a2a_t.observability.negotiation_metrics import (
            _METRIC_INSTRUMENTS,
            METRIC_NEGOTIATION_TOTAL_ROUNDS,
            report_terminal_negotiation_rounds,
        )

        reader = _install_metric_reader()
        _METRIC_INSTRUMENTS.clear()

        context = NegotiationContext("neg-e6", 3, 5, NegotiationPerformative.ACCEPT)

        monkeypatch.setattr(_otel_compat, "_ENABLED", False)
        report_terminal_negotiation_rounds(context)
        assert _metric_points(reader, METRIC_NEGOTIATION_TOTAL_ROUNDS) == []

        # 控制组：总开关打开 → 恰好 1 个样本
        monkeypatch.setattr(_otel_compat, "_ENABLED", True)
        report_terminal_negotiation_rounds(context)
        assert len(_metric_points(reader, METRIC_NEGOTIATION_TOTAL_ROUNDS)) == 1

    def test_master_off_facade_noop(self, monkeypatch) -> None:
        """E6: _ENABLED=false → trace_facade 包装的方法不产生任何 span。"""
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from a2a_t.observability import _otel_compat
        from a2a_t.observability.sdk_trace import trace_facade

        exporter = InMemorySpanExporter()
        trace.set_tracer_provider(TracerProvider())
        trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))

        class _Facade:
            def run(self) -> str:
                return "ok"

        monkeypatch.setattr(_otel_compat, "_ENABLED", False)
        assert trace_facade(_Facade()).run() == "ok"  # 调用照常，不抛错
        assert exporter.get_finished_spans() == ()

        # 控制组：总开关打开 → 恰好 1 个 span
        monkeypatch.setattr(_otel_compat, "_ENABLED", True)
        assert trace_facade(_Facade()).run() == "ok"
        assert len(exporter.get_finished_spans()) == 1


# --------------------------------------------------------------------------------------
# F: data volume control — sampler 透传 + scope_allowlist（仅 SDK 自装 provider 生效）
# --------------------------------------------------------------------------------------


def _install_inmemory_trace_exporter(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Route ``_do_setup`` at a real SDK install with an in-memory span exporter (spans only)."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    setup_module = importlib.import_module("a2a_t.observability.setup")
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(
        setup_module,
        "_build_exporters",
        lambda endpoint, protocol, headers=None: (exporter, None, None),
    )
    return exporter


class TestSamplerAndScope:
    """F: 自装 TracerProvider 的 sampler 定制与 instrumentation-scope 白名单。"""

    def test_sampler_passed_to_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F: config.sampler → ``TracerProvider(sampler=...)``（OTel Sampler 原样透传）。"""
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON

        from a2a_t.observability.config import A2ATObservabilityConfig
        from a2a_t.observability.setup import ensure_otel_configured

        _install_inmemory_trace_exporter(monkeypatch)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

        ensure_otel_configured(config=A2ATObservabilityConfig(sampler=ALWAYS_ON))

        provider = trace.get_tracer_provider()
        assert isinstance(provider, TracerProvider)
        assert provider.sampler is ALWAYS_ON

    def test_no_sampler_keeps_provider_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F: sampler 未配置 → provider 走 OTel 默认采样（现行为不变）。"""
        from a2a_t.observability.config import A2ATObservabilityConfig
        from a2a_t.observability.setup import ensure_otel_configured

        _install_inmemory_trace_exporter(monkeypatch)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

        ensure_otel_configured(config=A2ATObservabilityConfig())

        provider = trace.get_tracer_provider()
        assert isinstance(provider, TracerProvider)
        assert not hasattr(provider.sampler, "_scope_name")  # 非 scope-wrapper（现行为）

    def test_scope_allowlist_filters(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F: allowlist 外的 instrumentation scope → DROP；allowlist 内 → 透传内层 sampler。"""
        from a2a_t.observability.config import A2ATObservabilityConfig
        from a2a_t.observability.setup import ensure_otel_configured

        exporter = _install_inmemory_trace_exporter(monkeypatch)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

        ensure_otel_configured(config=A2ATObservabilityConfig(scope_allowlist=("a2at-observability",)))

        with trace.get_tracer("a2at-observability").start_as_current_span("sdk-span"):
            pass
        with trace.get_tracer("a2a-python-sdk").start_as_current_span("third-party-span"):
            pass

        # _do_setup installs a BatchSpanProcessor: force-flush before asserting.
        from a2a_t.observability.setup import flush

        flush()
        names = [span.name for span in exporter.get_finished_spans()]
        assert "sdk-span" in names  # allowlist 内 → 采样
        assert "third-party-span" not in names  # allowlist 外 → 采样掉

    def test_scope_in_allowlist_passes_through_to_inner_sampler(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F: allowlist 命中 → 决策透传内层 sampler（ALWAYS_OFF 时不采样）。"""
        from opentelemetry.sdk.trace.sampling import ALWAYS_OFF

        from a2a_t.observability.config import A2ATObservabilityConfig
        from a2a_t.observability.setup import ensure_otel_configured

        exporter = _install_inmemory_trace_exporter(monkeypatch)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

        ensure_otel_configured(
            config=A2ATObservabilityConfig(scope_allowlist=("a2at-observability",), sampler=ALWAYS_OFF)
        )

        with trace.get_tracer("a2at-observability").start_as_current_span("sdk-span"):
            pass
        assert not exporter.get_finished_spans()  # 透传 ALWAYS_OFF → 无 span

        # allowlist 外的 scope 同样被 DROP（双重生效）
        with trace.get_tracer("a2a-python-sdk").start_as_current_span("third-party-span"):
            pass
        assert not exporter.get_finished_spans()

    def test_scope_allowlist_tracer_wrap_idempotent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F: 同一 scope 重复 get_tracer（缓存命中）不得叠包 wrapper。"""
        from a2a_t.observability.config import A2ATObservabilityConfig
        from a2a_t.observability.setup import ensure_otel_configured

        _install_inmemory_trace_exporter(monkeypatch)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

        ensure_otel_configured(config=A2ATObservabilityConfig(scope_allowlist=("a2at-observability",)))

        provider: Any = trace.get_tracer_provider()
        first = provider.get_tracer("a2at-observability")
        second = provider.get_tracer("a2at-observability")
        assert first is second
        inner = getattr(first.sampler, "_inner", None)
        assert inner is not None
        assert not isinstance(inner, type(first.sampler))  # 未叠包

    def test_user_installed_provider_never_wrapped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F: 用户自装 provider → auto-config 跳过，绝不包 scope 过滤（文档 docstring 契约）。"""
        from a2a_t.observability.config import A2ATObservabilityConfig
        from a2a_t.observability.setup import ensure_otel_configured, is_otel_configured

        _install_inmemory_trace_exporter(monkeypatch)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

        user_tp = TracerProvider()
        trace.set_tracer_provider(user_tp)

        ensure_otel_configured(config=A2ATObservabilityConfig(scope_allowlist=("a2at-observability",)))

        assert is_otel_configured() is False
        assert trace.get_tracer_provider() is user_tp

    def test_scope_allowlist_get_tracer_old_sdk_compat(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """OTel 版本兼容：SDK <1.34（pyproject 下界 1.33）的 get_tracer 无 attributes 形参——
        TypeError 必须被兜住并回退到无 attributes 调用，而非让所有信号静默死亡。"""
        from opentelemetry.sdk.resources import Resource

        setup_module = importlib.import_module("a2a_t.observability.setup")

        provider = setup_module._build_scope_allowlist_provider(
            Resource.create({}), None, ("a2at-observability",)
        )

        # 模拟旧版 SDK 签名：get_tracer(name, version, schema_url) —— 无 attributes 形参
        real_get_tracer = TracerProvider.get_tracer

        def old_sdk_get_tracer(
            self: Any, name: str, version: str | None = None, schema_url: str | None = None
        ) -> Any:
            return real_get_tracer(self, name, version, schema_url)

        monkeypatch.setattr(TracerProvider, "get_tracer", old_sdk_get_tracer)

        # 4 个位置实参（含 attributes）→ TypeError → 回退重试成功，scope 包装照常生效
        tracer = provider.get_tracer("a2at-observability", "1.0", None, {"k": "v"})
        assert tracer is not None
        assert getattr(tracer.sampler, "_scope_name", None) == "a2at-observability"
        # 无 attributes 调用在同一（旧版）签名下也正常
        assert provider.get_tracer("a2at-observability", "1.0") is not None
