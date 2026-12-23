"""The sample-side switch for the A2A-T SDK's own observability layer.

``A2AT_SAMPLE_TRACE_SOURCE`` selects between the sample's own run trace (``local``, the
default) and a second, protocol-level trace produced by ``a2a_t.observability`` (``both``).
The SDK records A2A hops, negotiation and push spans; it does not record the run lifecycle,
Task-T, decisions, LLM generations or tester evidence, so ``both`` is additive and never
replaces the sample envelope.

Everything the sample configures for the SDK lives here:

- the decorators are initialized through their config object (``ensure_otel_configured`` on
  first observed use); the config carries the Langfuse OTLP headers, so the exporter never
  reads ``OTEL_EXPORTER_OTLP_HEADERS``;
- Langfuse ingests traces only: metrics and logs stay off;
- the SDK provider's state is reported through ``otel_status()`` instead of a bare boolean,
  and the batched exporter is flushed through the SDK's ``flush()`` at exit;
- the webhook receiver can LINK an arriving push back to its send trace.
"""

from __future__ import annotations

import atexit
import base64
import logging
import os
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Local copies keep this module import-cycle free: ``infra.config`` imports it at module load.
TRACE_BACKEND_LANGSMITH = "langsmith"
DEFAULT_LANGSMITH_ENDPOINT = "https://api.smith.langchain.com"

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


def _trace_backend(config: Any) -> str:
    """Return the configured trace backend (``langsmith`` when unset)."""
    return str(getattr(config, "trace_backend", TRACE_BACKEND_LANGSMITH) or TRACE_BACKEND_LANGSMITH)


def _langsmith_sdk_base(config: Any) -> str:
    """Return the LangSmith OTLP base (``.../otel``); the SDK appends ``/v1/traces``."""
    endpoint = str(getattr(config, "langsmith_endpoint", "") or DEFAULT_LANGSMITH_ENDPOINT).strip().rstrip("/")
    for suffix in ("/otel/v1/traces", "/v1/traces"):
        if endpoint.endswith(suffix):
            endpoint = endpoint[: -len(suffix)].rstrip("/")
            break
    if endpoint.endswith("/otel"):
        return endpoint
    return f"{endpoint}/otel"


def _langsmith_otlp_headers(config: Any) -> dict[str, str]:
    """Return the LangSmith OTLP headers; agent addressing wins over project addressing."""
    api_key = str(getattr(config, "langsmith_api_key", "") or "")
    if not api_key:
        return {}
    headers: dict[str, str] = {"x-api-key": api_key}
    workspace_id = str(getattr(config, "langsmith_workspace_id", "") or "").strip()
    if workspace_id:
        headers["X-Tenant-Id"] = workspace_id
    agent_id = str(getattr(config, "langsmith_agent_id", "") or "").strip()
    agent_environment = str(getattr(config, "langsmith_agent_environment", "") or "").strip().lower()
    if agent_id and agent_environment:
        headers["Langsmith-Agent-Id"] = agent_id
        headers["Langsmith-Agent-Environment"] = agent_environment
    else:
        project = str(getattr(config, "langsmith_project", "") or "default").strip() or "default"
        headers["Langsmith-Project"] = project
    return headers


def sdk_otlp_endpoint(config: Any) -> str:
    """Return the OTLP base URL of the selected backend, or ``""`` when unconfigured.

    An explicit ``A2AT_SAMPLE_SDK_OTLP_ENDPOINT`` always wins. Otherwise the backend's own
    endpoint is derived: LangSmith ``<endpoint>/otel`` (requires the key) or the legacy
    Langfuse ``<base>/api/public/otel``.
    """
    override = str(getattr(config, "sdk_otlp_endpoint", "") or "").strip()
    if override:
        return override.rstrip("/")
    if _trace_backend(config) == TRACE_BACKEND_LANGSMITH:
        if not str(getattr(config, "langsmith_api_key", "") or ""):
            return ""
        return _langsmith_sdk_base(config)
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


def sample_attributes() -> dict[str, str]:
    """Return the business correlation attributes written onto SDK spans.

    The SDK never learns the sample's run identity; these attributes put the run id (and the
    conversation id when bound) on the protocol spans so a backend can filter by run.
    """
    from infra.tracing.propagation import current_conversation_id, current_run_id

    attributes: dict[str, str] = {}
    run_id = current_run_id()
    if run_id:
        attributes["sample.run.id"] = run_id
        attributes["langsmith.metadata.sample.run.id"] = run_id
    conversation_id = current_conversation_id()
    if conversation_id:
        attributes["sample.conversation.id"] = conversation_id
        attributes["langsmith.metadata.sample.conversation.id"] = conversation_id
    return attributes


def _sample_attribute_provider(span_name: str, attributes: Mapping[str, Any]) -> Mapping[str, Any]:
    """Server entry-span extension point: merge the sample correlation attributes."""
    del span_name, attributes
    return sample_attributes()


def sdk_observability_config(config: Any) -> Any | None:
    """Return the SDK config the client/server decorators should receive, or ``None``.

    The decorators call ``ensure_otel_configured(config)`` on first use, so this object — not
    ``setup()`` — is what selects the HTTP exporter protocol and carries the Langfuse headers.
    Langfuse ingests traces only, so metrics and logs stay off.
    """
    if not sdk_trace_enabled(config):
        return None
    from a2a_t.observability import A2ATObservabilityConfig

    headers = (
        _langsmith_otlp_headers(config)
        if _trace_backend(config) == TRACE_BACKEND_LANGSMITH
        else langfuse_otlp_headers(config)
    )
    return A2ATObservabilityConfig(
        endpoint=sdk_otlp_endpoint(config) or None,
        protocol=str(getattr(config, "sdk_otlp_protocol", "") or DEFAULT_SDK_OTLP_PROTOCOL),
        service_name=os.getenv("OTEL_SERVICE_NAME") or None,
        otlp_headers=headers or None,
        metric_enabled=False,
        log_enabled=False,
        attribute_provider=_sample_attribute_provider,
    )


def sdk_child_env(config: Any, *, service_name: str) -> dict[str, str]:
    """Return the child-process environment that enables ``both`` mode.

    ``local`` returns an empty mapping so the launcher adds nothing and the child never sees a
    trace source it should not act on. ``both`` only needs the mode itself and the per-process
    service name: the endpoint, protocol, headers and signal switches travel through
    ``sdk_observability_config``.
    """
    if not sdk_trace_enabled(config):
        return {}
    endpoint = sdk_otlp_endpoint(config)
    if not endpoint:
        needs = (
            "LANGSMITH_API_KEY / LANGSMITH_ENDPOINT"
            if _trace_backend(config) == TRACE_BACKEND_LANGSMITH
            else "LANGFUSE_BASE_URL"
        )
        raise ValueError(
            f"{TRACE_SOURCE_ENV_KEY}=both needs {needs} or A2AT_SAMPLE_SDK_OTLP_ENDPOINT"
        )
    return {
        TRACE_SOURCE_ENV_KEY: TRACE_SOURCE_BOTH,
        "OTEL_SERVICE_NAME": service_name,
    }


def _sdk_status() -> tuple[bool, str, str]:
    """Return ``(configured, provider_owner, reason)`` from the SDK, best effort."""
    try:
        from a2a_t.observability import otel_status

        status = otel_status()
        return (
            bool(getattr(status, "configured", False)),
            str(getattr(status, "provider_owner", "none")),
            str(getattr(status, "reason", "")),
        )
    except Exception:  # noqa: BLE001 - an observability probe must not break a run
        return False, "none", "SDK observability unavailable"


def warn_if_sdk_unconfigured(config: Any) -> None:
    """Warn once per run when ``both`` is on but the SDK never configured a provider.

    The SDK skips auto-config when another library already owns the global tracer provider;
    without this line the run would look observed while producing no SDK spans.
    """
    if not sdk_trace_enabled(config):
        return
    configured, owner, reason = _sdk_status()
    if configured:
        return
    _LOGGER.warning(
        "A2AT_SAMPLE_TRACE_SOURCE=both but the SDK OTel provider is not configured "
        "(provider_owner=%s, reason=%s); the run has no SDK protocol spans",
        owner,
        reason or "unknown",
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
    """Flush the SDK-installed providers (or ``provider`` when one is passed).

    ``provider`` is kept for tests and for callers that own a provider; the production path
    uses the SDK's own ``flush()``, which never touches a user-installed provider.
    """
    try:
        if provider is None:
            from a2a_t.observability import flush

            flush(timeout_seconds=int(timeout_seconds))
            return
        force_flush = getattr(provider, "force_flush", None)
        if callable(force_flush):
            force_flush(int(timeout_seconds * 1000))
    except Exception:  # noqa: BLE001 - flushing must never break shutdown
        _LOGGER.debug("SDK trace flush failed", exc_info=True)


def push_linker(config: Any) -> Callable[[str, str, str], AbstractContextManager[Any]]:
    """Return the webhook LINK factory for this process (no-op outside ``both``).

    The returned callable receives ``(traceparent, task_id, context_id)`` and produces a
    context manager around one arriving push. In ``local`` mode it is a null context: the
    receiver never imports the SDK.
    """
    if not sdk_trace_enabled(config):

        def _noop(traceparent: str, task_id: str, context_id: str) -> AbstractContextManager[Any]:
            del traceparent, task_id, context_id
            return nullcontext()

        return _noop
    return _push_link_span


def _push_link_span(traceparent: str, task_id: str, context_id: str) -> AbstractContextManager[Any]:
    """LINK one arriving push to the send trace; never raises, no-op on bad input."""
    if not traceparent:
        return nullcontext()
    try:
        from a2a_t.observability import A2ATSpan, span_context_from_traceparent

        if span_context_from_traceparent(traceparent) is None:
            return nullcontext()
    except Exception:  # noqa: BLE001 - tracing must not break the callback
        return nullcontext()
    attributes: dict[str, str] = {}
    if task_id:
        attributes["a2at.task.id"] = task_id
    if context_id:
        attributes["a2at.context.id"] = context_id
    try:
        return A2ATSpan(
            "pushNotification.received",
            kind="CONSUMER",
            attributes=attributes or None,
            link_traceparents=(traceparent,),
        )
    except Exception:  # noqa: BLE001 - tracing must not break the callback
        _LOGGER.debug("push LINK span creation failed", exc_info=True)
        return nullcontext()
