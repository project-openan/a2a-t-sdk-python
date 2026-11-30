"""The sample-side switch for the A2A-T SDK's own observability layer.

``A2AT_SAMPLE_TRACE_SOURCE`` selects between the sample's own run trace (``local``, the
default) and a second, protocol-level trace produced by ``a2a_t.observability`` (``both``).
The SDK records A2A hops, negotiation and push spans; it does not record the run lifecycle,
Task-T, decisions, LLM generations or tester evidence, so ``both`` is additive and never
replaces the sample envelope.

Everything the sample must work around in the SDK lives here:

- the decorators are initialized through their config object instead of ``setup()`` (which
  always uses gRPC);
- OTLP auth travels through ``OTEL_EXPORTER_OTLP_HEADERS`` because the SDK config has no
  header field;
- only traces are enabled: Langfuse ingests OTLP traces, not metrics or logs;
- a missing global provider is reported instead of failing silently, and the batched
  exporter is flushed on a best-effort shutdown.
"""

from __future__ import annotations

import atexit
import base64
import logging
import os
from collections.abc import Mapping
from typing import Any

_LOGGER = logging.getLogger(__name__)

TRACE_SOURCE_ENV_KEY = "A2AT_SAMPLE_TRACE_SOURCE"
TRACE_SOURCE_LOCAL = "local"
TRACE_SOURCE_BOTH = "both"
TRACE_SOURCES = (TRACE_SOURCE_LOCAL, TRACE_SOURCE_BOTH)

#: Langfuse Cloud (and self-hosted) OTLP base. The SDK appends ``/v1/traces`` itself.
LANGFUSE_OTLP_PATH = "/api/public/otel"
DEFAULT_SDK_OTLP_PROTOCOL = "http/protobuf"


def sdk_trace_enabled(config: Any) -> bool:
    """Return whether ``both`` mode is selected for this process."""
    return str(getattr(config, "trace_source", TRACE_SOURCE_LOCAL)) == TRACE_SOURCE_BOTH


def sdk_otlp_endpoint(config: Any) -> str:
    """Return the OTLP base URL: an explicit override, else the Langfuse ingestion base."""
    override = str(getattr(config, "sdk_otlp_endpoint", "") or "").strip()
    if override:
        return override.rstrip("/")
    base = str(getattr(config, "langfuse_base_url", "") or "").strip().rstrip("/")
    return f"{base}{LANGFUSE_OTLP_PATH}" if base else ""


def langfuse_otlp_headers(config: Any) -> dict[str, str]:
    """Return the Langfuse OTLP headers, empty when either key is missing.

    The same header set the sample's private Langfuse exporter sends; Langfuse Cloud needs the
    ingestion-version header to process a batch in real time.
    """
    public_key = str(getattr(config, "langfuse_public_key", "") or "")
    secret_key = str(getattr(config, "langfuse_secret_key", "") or "")
    if not public_key or not secret_key:
        return {}
    auth = base64.b64encode(f"{public_key}:{secret_key}".encode("utf-8")).decode("ascii")
    return {
        "Authorization": f"Basic {auth}",
        "x-langfuse-public-key": public_key,
        "x-langfuse-ingestion-version": "4",
        "x-langfuse-sdk-name": "python",
        "x-langfuse-sdk-version": "5.1.0",
    }


def _headers_env(headers: Mapping[str, str]) -> str:
    """Render OTLP headers as the ``key=value,key=value`` form the exporter parses."""
    return ",".join(f"{key}={value}" for key, value in headers.items())


def sdk_observability_config(config: Any) -> Any | None:
    """Return the SDK config the client/server decorators should receive, or ``None``.

    The decorators call ``ensure_otel_configured(config)`` on first use, so this object — not
    ``setup()`` — is what selects the HTTP exporter protocol.
    """
    if not sdk_trace_enabled(config):
        return None
    from a2a_t.observability import A2ATObservabilityConfig

    return A2ATObservabilityConfig(
        endpoint=sdk_otlp_endpoint(config) or None,
        protocol=str(getattr(config, "sdk_otlp_protocol", "") or DEFAULT_SDK_OTLP_PROTOCOL),
        service_name=os.getenv("OTEL_SERVICE_NAME") or None,
    )


def sdk_child_env(config: Any, *, service_name: str) -> dict[str, str]:
    """Return the child-process environment that enables ``both`` mode.

    ``local`` returns an empty mapping so the launcher adds nothing and the child never sees
    an ``OTEL_*`` variable or a trace source it should not act on.
    """
    if not sdk_trace_enabled(config):
        return {}
    endpoint = sdk_otlp_endpoint(config)
    if not endpoint:
        raise ValueError(
            f"{TRACE_SOURCE_ENV_KEY}=both needs LANGFUSE_BASE_URL or A2AT_SAMPLE_SDK_OTLP_ENDPOINT"
        )
    headers = langfuse_otlp_headers(config)
    env = {
        TRACE_SOURCE_ENV_KEY: TRACE_SOURCE_BOTH,
        "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint,
        "OTEL_EXPORTER_OTLP_PROTOCOL": str(
            getattr(config, "sdk_otlp_protocol", "") or DEFAULT_SDK_OTLP_PROTOCOL
        ),
        "A2AT_OBSERVABILITY_ENABLED": "true",
        "A2AT_TRACE_ENABLED": "true",
        # Langfuse ingests traces. Metrics and logs would be posted to unsupported paths.
        "A2AT_METRIC_ENABLED": "false",
        "A2AT_LOG_ENABLED": "false",
        "A2AT_CONSOLE_EXPORTER": "false",
        "A2AT_EXPORTER_PROTOCOL": str(
            getattr(config, "sdk_otlp_protocol", "") or DEFAULT_SDK_OTLP_PROTOCOL
        ),
        "OTEL_SERVICE_NAME": service_name,
    }
    if headers:
        env["OTEL_EXPORTER_OTLP_HEADERS"] = _headers_env(headers)
    return env


def _is_configured() -> bool:
    """Return whether the SDK installed its OTel provider (best effort, never raises)."""
    try:
        from a2a_t.observability import is_otel_configured

        return bool(is_otel_configured())
    except Exception:  # noqa: BLE001 - an observability probe must not break a run
        return False


def warn_if_sdk_unconfigured(config: Any) -> None:
    """Warn once per run when ``both`` is on but the SDK never configured a provider.

    The SDK skips auto-config silently when another library already owns the global tracer
    provider; without this line the run would look observed while producing no SDK spans.
    """
    if not sdk_trace_enabled(config) or _is_configured():
        return
    _LOGGER.warning(
        "A2AT_SAMPLE_TRACE_SOURCE=both but the SDK OTel provider is not configured; "
        "the run has no SDK protocol spans (another library may own the global tracer provider)"
    )


def install_flush_at_exit(config: Any) -> None:
    """Register the best-effort SDK flush when ``both`` mode owns batched spans."""
    if sdk_trace_enabled(config):
        atexit.register(flush_sdk_trace_provider)


def flush_sdk_trace_provider(
    *,
    timeout_seconds: float = 5.0,
    provider: Any | None = None,
) -> None:
    """Best-effort flush of the batched SDK span exporter (the SDK exposes no flush API)."""
    try:
        if provider is None:
            from opentelemetry import trace as otel_trace

            provider = otel_trace.get_tracer_provider()
        force_flush = getattr(provider, "force_flush", None)
        if callable(force_flush):
            force_flush(int(timeout_seconds * 1000))
    except Exception:  # noqa: BLE001 - flushing must never break shutdown
        _LOGGER.debug("SDK trace flush failed", exc_info=True)
