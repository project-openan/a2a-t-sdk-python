"""OTel auto-configuration: TracerProvider + MeterProvider + LoggerProvider + Exporters + Resource.

Zero-code setup for all three signals (Trace/Metric/Log). Console exporter fallback
when no OTLP endpoint is configured. Per-signal toggles respected. Existing user
providers are never overridden. OTLP exporter headers: explicit ``otlp_headers``
config > ``OTEL_EXPORTER_OTLP_HEADERS`` env > None.

Console misconfig protection (spec E5): an OTLP endpoint configured into a process
missing the exporter package defaults to NoOp (NOT console stdout spam); the console
fallback in that case requires an explicit ``A2AT_CONSOLE_EXPORTER=true`` opt-in. The
no-endpoint dev default (console) is unchanged.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from a2a_t.observability import _otel_compat
from a2a_t.observability.config import A2ATObservabilityConfig

logger = logging.getLogger("a2at.observability")

_otel_configured = False
_OTLP_LOG_HANDLER_ATTACHED = False
_SDK_AVAILABLE: bool | None = None
# Providers installed by THIS module (spec E3): flush()/shutdown() consume this
# registry only — user-installed providers are never touched, and shutdown()
# clearing it makes the lifecycle idempotent.
_INSTALLED_PROVIDERS: list[Any] = []


@dataclass
class OtelStatus:
    """Diagnostics for the observability auto-config (spec E4): why telemetry is (not) flowing.

    Three states via ``provider_owner``: ``"none"`` (OTel missing or nothing
    configured yet), ``"user"`` (a user-installed provider made auto-config skip),
    ``"sdk"`` (the SDK auto-configured this process).
    """

    configured: bool
    reason: str
    provider_owner: str  # "sdk" | "user" | "none"


def _sdk_available() -> bool:
    """Check (once) whether opentelemetry-sdk is importable; cache the result."""
    global _SDK_AVAILABLE
    if _SDK_AVAILABLE is None:
        try:
            import opentelemetry.sdk  # noqa: F401
            _SDK_AVAILABLE = True
        except ImportError:
            logger.warning("opentelemetry-sdk not installed; OTel auto-config skipped")
            _SDK_AVAILABLE = False
    return _SDK_AVAILABLE


def is_otel_configured() -> bool:
    return _otel_configured


def otel_status() -> OtelStatus:
    """Return auto-config diagnostics (spec E4): not_installed / skipped(reason) / configured."""
    if not _otel_compat.otel_installed:
        return OtelStatus(configured=False, reason="opentelemetry not installed", provider_owner="none")
    if _otel_configured:
        return OtelStatus(configured=True, reason="sdk auto-configured", provider_owner="sdk")
    # OTel installed but not configured by us — check whether the user set a provider.
    from opentelemetry import trace as trace_api

    if not isinstance(trace_api.get_tracer_provider(), trace_api.ProxyTracerProvider):
        return OtelStatus(
            configured=False,
            reason="user-installed provider detected; auto-config skipped",
            provider_owner="user",
        )
    return OtelStatus(configured=False, reason="not yet configured", provider_owner="none")


def _normalize_protocol(raw: str | None) -> str:
    """Lowercase, strip and alias-normalize the OTLP protocol; invalid → grpc (warned).

    Shared by the env path (``get_protocol``) and the config path
    (``_do_setup``): ``http`` is an alias for ``http/protobuf``; case and
    surrounding whitespace are insignificant; anything else falls back to
    ``grpc`` with a warning instead of silently dialing gRPC against an HTTP
    port.
    """
    value = (raw or "grpc").strip().lower()
    if value in ("grpc", "http/protobuf", "http"):
        return "http/protobuf" if value.startswith("http") else "grpc"
    logger.warning("Invalid A2AT exporter protocol %r; falling back to grpc", value)
    return "grpc"


def get_protocol() -> str:
    """Return the OTLP protocol ('grpc' or 'http/protobuf'); invalid values fall back to grpc."""
    return _normalize_protocol(os.getenv("A2AT_EXPORTER_PROTOCOL", "grpc"))


def ensure_otel_configured(config: A2ATObservabilityConfig | None = None) -> None:
    """Idempotent trigger: called by decorators on first use.

    When ``config`` is provided, its ``endpoint`` / ``protocol`` / ``service_name``
    / ``otlp_headers`` fields are honored (they already carry the env fallbacks
    resolved at config construction, so an unset field keeps behaving like the
    env-only path; ``otlp_headers`` falls back to ``OTEL_EXPORTER_OTLP_HEADERS``
    inside ``_do_setup``); ``None`` keeps the pure env behavior.
    """
    if _otel_configured or not _otel_compat.is_enabled():
        return
    if config is None:
        _do_setup()
        return
    _do_setup(
        endpoint=config.endpoint,
        protocol=config.protocol,
        service_name=config.service_name,
        headers=config.otlp_headers,
    )


def setup(
    endpoint: str | None = None, service_name: str | None = None, protocol: str | None = None
) -> None:
    """Explicit setup entry point; parameters override env vars."""
    global _otel_configured
    if _otel_configured:
        return
    _do_setup(endpoint=endpoint, service_name=service_name, protocol=protocol)


def flush(timeout_seconds: int = 5) -> None:
    """Flush all SDK-installed providers (trace/meter/log); user-installed untouched.

    Failure to flush one provider is logged and does not block the others —
    flush must never break an application's shutdown path.
    """
    for provider in _INSTALLED_PROVIDERS:
        try:
            if hasattr(provider, "force_flush"):
                provider.force_flush(timeout_millis=timeout_seconds * 1000)
        except Exception:  # noqa: BLE001 - one failed provider must not block the rest
            logger.warning("a2at: flush failed", exc_info=True)


def shutdown() -> None:
    """Shut down all SDK-installed providers; idempotent; user-installed untouched."""
    for provider in list(_INSTALLED_PROVIDERS):
        try:
            if hasattr(provider, "shutdown"):
                provider.shutdown()
        except Exception:  # noqa: BLE001 - one failed provider must not block the rest
            logger.warning("a2at: shutdown failed", exc_info=True)
    _INSTALLED_PROVIDERS.clear()


def _resolve_otlp_headers(explicit: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """OTLP header priority: explicit config > ``OTEL_EXPORTER_OTLP_HEADERS`` env > None.

    Env format follows the OTel spec (``key1=value1,key2=value2``); entries without
    ``=`` are skipped so one malformed pair cannot take the whole auto-config down.
    """
    if explicit:
        return dict(explicit)
    raw = os.getenv("OTEL_EXPORTER_OTLP_HEADERS")
    if not raw:
        return None
    return dict(item.split("=", 1) for item in raw.split(",") if "=" in item)


def _do_setup(
    endpoint: str | None = None,
    service_name: str | None = None,
    protocol: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> None:
    global _otel_configured
    if not _otel_compat.otel_installed:
        logger.warning("OpenTelemetry not installed; auto-config skipped")
        return
    if not _sdk_available():
        return
    from opentelemetry import trace as trace_api
    from opentelemetry.sdk.trace import TracerProvider

    # Step 1: respect existing provider. ProxyTracerProvider lives at the API level
    # (opentelemetry.trace) in OTel 1.44.0; sdk.trace.export has no such class.
    if not isinstance(trace_api.get_tracer_provider(), trace_api.ProxyTracerProvider):
        logger.debug("User already configured OTel; skipping auto-config")
        return

    try:
        resolved_endpoint = endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        resolved_name = (
            service_name or os.getenv("OTEL_SERVICE_NAME") or os.getenv("A2AT_SERVICE_NAME") or "a2a-t-agent"
        )
        resolved_protocol = _normalize_protocol(protocol)
        resolved_headers = _resolve_otlp_headers(headers)
        resource = _build_resource(resolved_name)
        span_exporter, metric_exporter, log_exporter = _build_exporters(
            resolved_endpoint, resolved_protocol, headers=resolved_headers
        )

        # Step 3: Providers (per-signal) — each install lands in the registry so
        # flush()/shutdown() manage exactly what WE installed (spec E3).
        if span_exporter is not None and _otel_compat.is_trace_enabled():
            tp = TracerProvider(resource=resource)
            tp.add_span_processor(_build_span_processor(span_exporter))
            trace_api.set_tracer_provider(tp)
            _INSTALLED_PROVIDERS.append(tp)

        if metric_exporter is not None and _otel_compat.is_metric_enabled():
            _INSTALLED_PROVIDERS.append(_setup_meter_provider(resource, metric_exporter))

        if log_exporter is not None and _otel_compat.is_log_enabled():
            _INSTALLED_PROVIDERS.append(_setup_logger_provider(resource, log_exporter))

        _otel_configured = True
        if resolved_endpoint is None and span_exporter is not None:
            logger.warning("No OTLP endpoint configured; using Console exporters (dev mode)")
    except Exception:
        logger.warning("OTel auto-config failed", exc_info=True)


def _build_resource(service_name: str) -> Any:
    from opentelemetry.sdk.resources import Resource

    from a2a_t import __version__

    attributes: dict[str, str] = {
        "service.name": service_name,
        "service.version": __version__,
    }
    # agent.role: env opt-in only (no default); decorators do not set it implicitly.
    agent_role = os.getenv("A2AT_AGENT_ROLE")
    if agent_role:
        attributes["agent.role"] = agent_role
    return Resource.create(attributes)


def _build_console_exporters() -> tuple[Any, Any, Any]:
    from opentelemetry.sdk._logs.export import ConsoleLogExporter
    from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
    from opentelemetry.sdk.trace.export import ConsoleSpanExporter

    return ConsoleSpanExporter(), ConsoleMetricExporter(), ConsoleLogExporter()


def _build_http_exporters(endpoint: str, headers: dict[str, str] | None = None) -> tuple[Any, Any, Any]:
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    base = endpoint.rstrip("/")
    return (
        OTLPSpanExporter(endpoint=f"{base}/v1/traces", headers=headers),
        OTLPMetricExporter(endpoint=f"{base}/v1/metrics", headers=headers),
        OTLPLogExporter(endpoint=f"{base}/v1/logs", headers=headers),
    )


def _build_grpc_exporters(endpoint: str, headers: dict[str, str] | None = None) -> tuple[Any, Any, Any]:
    from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    return (
        OTLPSpanExporter(endpoint=endpoint, headers=headers),
        OTLPMetricExporter(endpoint=endpoint, headers=headers),
        OTLPLogExporter(endpoint=endpoint, headers=headers),
    )


def _console_exporter_enabled() -> bool:
    """``A2AT_CONSOLE_EXPORTER`` (default true): the dev-mode Console fallback can
    be turned off for production processes where stdout spam is undesirable."""
    return os.getenv("A2AT_CONSOLE_EXPORTER", "true").strip().lower() not in {"0", "false", "no", "off"}


def _console_exporter_explicitly_enabled() -> bool:
    """E5: the console fallback after an ImportError needs an EXPLICIT opt-in.

    ``A2AT_CONSOLE_EXPORTER`` defaults to true for the no-endpoint dev path, so
    "default true" cannot also gate the misconfig path: an OTLP endpoint
    configured into a process missing the exporter package must not silently
    degrade into console stdout spam. Only an explicitly set truthy value
    (escape hatch) re-enables the old fallback behavior.
    """
    return os.getenv("A2AT_CONSOLE_EXPORTER") is not None and _console_exporter_enabled()


def _build_exporters(
    endpoint: str | None, protocol: str, headers: dict[str, str] | None = None
) -> tuple[Any, Any, Any]:
    if endpoint is None:
        if not _console_exporter_enabled():
            logger.info(
                "A2AT_CONSOLE_EXPORTER=false and no OTLP endpoint configured: "
                "signals stay NoOp (no exporters installed)"
            )
            return None, None, None
        return _build_console_exporters()

    try:
        if protocol == "http/protobuf":
            return _build_http_exporters(endpoint, headers)
        return _build_grpc_exporters(endpoint, headers)
    except ImportError:
        if not _console_exporter_explicitly_enabled():
            logger.warning(
                "OTLP %s exporter package unavailable; signals stay NoOp; "
                "set A2AT_CONSOLE_EXPORTER=true for dev console fallback",
                protocol,
            )
            return None, None, None
        logger.warning(
            "OTLP %s exporter package unavailable; falling back to Console exporters (dev mode)",
            protocol,
            exc_info=True,
        )
        return _build_console_exporters()


def _build_span_processor(exporter: Any) -> Any:
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    return BatchSpanProcessor(exporter)


def _setup_meter_provider(resource: Any, exporter: Any) -> Any:
    from opentelemetry import metrics as metrics_api
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

    reader = PeriodicExportingMetricReader(exporter)
    mp = MeterProvider(resource=resource, metric_readers=[reader])
    metrics_api.set_meter_provider(mp)
    return mp


def _setup_logger_provider(resource: Any, exporter: Any) -> Any:
    global _OTLP_LOG_HANDLER_ATTACHED
    from opentelemetry._logs import set_logger_provider
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

    lp = LoggerProvider(resource=resource)
    lp.add_log_record_processor(BatchLogRecordProcessor(exporter))
    set_logger_provider(lp)

    if not _OTLP_LOG_HANDLER_ATTACHED:
        handler = LoggingHandler(level=logging.DEBUG, logger_provider=lp)
        logging.getLogger("a2at.observability").addHandler(handler)
        _OTLP_LOG_HANDLER_ATTACHED = True
    return lp
