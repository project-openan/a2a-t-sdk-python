"""Best-effort LangSmith export of one client run's Run Explorer spans.

The sample records every protocol, intent, approval, LLM and tool event as one span in
:mod:`infra.tracing.trace`. This module replays that stream into LangSmith's OpenTelemetry
ingestion endpoint instead of adding a second instrumentation layer:

* one LangSmith trace per run (or per correction chain under a workflow root);
* one run per Run Explorer phase, negotiation round and recorded span;
* ``llm`` spans become ``llm`` runs with model and token usage;
* ``tool`` spans become ``tool`` runs;
* every other span stays a ``chain`` run.

The exporter never changes the protocol flow. It is optional: without an API key every call is a
no-op, and every export failure is swallowed into a warning that the run snapshot can display.

OpenTelemetry exports the span hierarchy through the OTLP trace/span ids, so the W3C
``traceparent`` propagation of :mod:`infra.tracing.propagation` keeps local A2A hops and server
spans on the same LangSmith trace. LangSmith derives the root run id from the root OTel span id
(``00000000-0000-0000-<span-id>``), which is the ``traceId`` exposed by the snapshot.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Final

from a2a_t.observability.attributes import (
    ATTR_GEN_AI_OPERATION_NAME,
    ATTR_GEN_AI_REQUEST_MODEL,
    ATTR_GEN_AI_RESPONSE_MODEL,
    ATTR_GEN_AI_USAGE_INPUT_TOKENS,
    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS,
)

from infra.config import (
    TRACE_BACKEND_LANGSMITH,
    TRACE_SPAN_LEVEL_FULL,
    TRACE_SPAN_LEVEL_MINIMAL,
    SampleConfig,
)
from infra.tracing.langfuse import (
    _ALWAYS_EXPORT_KINDS,
    _PAYLOAD_KINDS,
    _PHASE_EXPORT_KINDS,
    _STRUCTURAL_FIELDS,
    _TERMINAL_STATUS_STATES,
    LangfuseRunMetadata,
    _as_str,
    _current_parent_context,
    _final_payload,
    _iso_to_ns,
    _json_value,
    _now_ns,
    _observation_name,
    _observation_payload,
    _span_end_ns,
    _status_state,
    _usage_details,
    _valid_span_id,
    _valid_trace_id,
)

_LOGGER = logging.getLogger("ran_energy_saving.langsmith")

#: Instrumentation scope of the exporter.
LANGSMITH_SCOPE_NAME: Final[str] = "ran_energy_saving.trace"

#: LangSmith OTel attribute contract (see "Core LangSmith attributes" in the LangSmith docs).
LANGSMITH_SPAN_KIND_ATTRIBUTE: Final[str] = "langsmith.span.kind"
LANGSMITH_TRACE_NAME_ATTRIBUTE: Final[str] = "langsmith.trace.name"
LANGSMITH_TRACE_ID_ATTRIBUTE: Final[str] = "langsmith.trace.id"
LANGSMITH_SPAN_ID_ATTRIBUTE: Final[str] = "langsmith.span.id"
LANGSMITH_SPAN_PARENT_ID_ATTRIBUTE: Final[str] = "langsmith.span.parent_id"
LANGSMITH_IS_ROOT_ATTRIBUTE: Final[str] = "langsmith.is_root"
LANGSMITH_SESSION_ID_ATTRIBUTE: Final[str] = "langsmith.trace.session_id"
LANGSMITH_SESSION_NAME_ATTRIBUTE: Final[str] = "langsmith.trace.session_name"
LANGSMITH_METADATA_PREFIX: Final[str] = "langsmith.metadata."
LANGSMITH_TAGS_ATTRIBUTE: Final[str] = "langsmith.span.tags"
LANGSMITH_INPUTS_ATTRIBUTE: Final[str] = "input.value"
LANGSMITH_OUTPUTS_ATTRIBUTE: Final[str] = "output.value"

#: GenAI semantic-convention keys, matching the A2A-T SDK and GenAI-aware collectors.
GEN_AI_USAGE_TOTAL_TOKENS_ATTRIBUTE: Final[str] = "gen_ai.usage.total_tokens"
GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS_ATTRIBUTE: Final[str] = "gen_ai.usage.cache_read.input_tokens"

#: OTLP request timeout and the batch processor's export budget (mirrors the Langfuse exporter).
_OTLP_TIMEOUT_SECONDS: Final[float] = 30.0
#: Batch schedule delay: the exporter also flushes explicitly at run end.
_BATCH_SCHEDULE_DELAY_MILLIS: Final[int] = 1000
#: Maximum accepted audit entries of a long-lived UI process.
_MAX_AUDITED_TRACES: Final[int] = 512

try:  # pragma: no cover - exercised by the import-guard test
    from opentelemetry.context import Context
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import IdGenerator, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExportResult
    from opentelemetry.trace import Status, StatusCode, format_span_id, format_trace_id, set_span_in_context

    LANGSMITH_AVAILABLE = True
except ImportError:  # pragma: no cover - default test environment installs the SDK
    Context = None  # type: ignore[assignment,misc]
    IdGenerator = object  # type: ignore[assignment,misc]
    Resource = None  # type: ignore[assignment,misc]
    TracerProvider = None  # type: ignore[assignment,misc]
    BatchSpanProcessor = None  # type: ignore[assignment,misc]
    SpanExportResult = None  # type: ignore[assignment,misc]
    Status = None  # type: ignore[assignment,misc]
    StatusCode = None  # type: ignore[assignment,misc]
    format_span_id = None  # type: ignore[assignment]
    format_trace_id = None  # type: ignore[assignment]
    set_span_in_context = None  # type: ignore[assignment]
    LANGSMITH_AVAILABLE = False

#: Desired OTel trace id of the next root span of the exporter provider. The custom id generator
#: reads it so a run's root anchor keeps the sample's chain trace id without a synthetic parent
#: span (a fake parent would make LangSmith buffer or drop the root).
_DESIRED_TRACE_ID: ContextVar[int | None] = ContextVar("a2a2_langsmith_desired_trace_id", default=None)


class _RunIdGenerator(IdGenerator):  # type: ignore[misc,valid-type]
    """Id generator that lets a root span take the run's chain trace id."""

    def generate_trace_id(self) -> int:
        desired = _DESIRED_TRACE_ID.get()
        if desired is not None and desired > 0:
            return desired
        return random.getrandbits(128) or 1

    def generate_span_id(self) -> int:
        return random.getrandbits(64) or 1

    def is_trace_id_random(self) -> bool:
        return _DESIRED_TRACE_ID.get() is None

LangSmithRunMetadata = LangfuseRunMetadata


def langsmith_otlp_endpoint(config: SampleConfig) -> str:
    """Return the LangSmith OTLP traces endpoint (base URL + ``/otel/v1/traces``)."""
    base = (config.langsmith_endpoint or "").strip().rstrip("/")
    if base.endswith("/otel/v1/traces"):
        return base
    if base.endswith("/otel"):
        return f"{base}/v1/traces"
    return f"{base}/otel/v1/traces"


def langsmith_api_base(config: SampleConfig) -> str:
    """Return the LangSmith REST API base URL (without ``/otel``)."""
    base = (config.langsmith_endpoint or "").strip().rstrip("/")
    for suffix in ("/otel/v1/traces", "/otel"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def langsmith_otlp_headers(config: SampleConfig) -> dict[str, str]:
    """Return the OTLP ingestion headers of one LangSmith destination.

    Agent-based workspaces use ``Langsmith-Agent-Id`` + ``Langsmith-Agent-Environment``; a
    project-based workspace uses ``Langsmith-Project``. LangSmith rejects requests that combine
    both. ``X-Tenant-Id`` names the workspace when the key is not scoped to a single workspace.
    """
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


def langsmith_export_active(config: SampleConfig) -> bool:
    """Return whether a live run creates a LangSmith exporter (mirrors the create guard)."""
    return (
        str(getattr(config, "trace_backend", TRACE_BACKEND_LANGSMITH)) == TRACE_BACKEND_LANGSMITH
        and bool(getattr(config, "langsmith_configured", False))
        and LANGSMITH_AVAILABLE
    )


def langsmith_trace_id_from_span_id(span_id: str) -> str:
    """Return the LangSmith root run UUID derived from one OTel root span id.

    LangSmith's OTLP ingestion maps an OTel span id (8 bytes) to a UUID with the high bytes
    zeroed: ``00000000-0000-0000-<first 4 hex>-<remaining 12 hex>``. Because the root span id is
    persisted for a workflow chain, every retry resolves the same trace id.
    """
    normalized = (span_id or "").strip().lower()
    if len(normalized) == 16 and all(character in "0123456789abcdef" for character in normalized):
        return f"00000000-0000-0000-{normalized[:4]}-{normalized[4:]}"
    return ""


def _trace_id_text(trace_id: int) -> str:
    formatter = format_trace_id
    return formatter(trace_id) if callable(formatter) else format(trace_id, "032x")


def _span_id_text(span_id: int) -> str:
    formatter = format_span_id
    return formatter(span_id) if callable(formatter) else format(span_id, "016x")


def _workflow_parent_context(trace_id: str, span_id: str) -> Any:
    """Return a context parented to an already-exported LangSmith/OTel anchor span."""
    try:
        from opentelemetry import trace

        context = trace.SpanContext(
            trace_id=int(trace_id, 16),
            span_id=int(span_id, 16),
            is_remote=True,
            trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED),
        )
        return set_span_in_context(trace.NonRecordingSpan(context))
    except Exception:  # noqa: BLE001 - observability must never break the run
        _LOGGER.debug("synthetic parent context failed", exc_info=True)
        return Context()


# -- export audit ---------------------------------------------------------------------------


@dataclass
class _TraceExportAudit:
    """Span delivery of one trace, counted per export attempt."""

    batches: int = 0
    rejected_batches: int = 0
    spans: int = 0
    lost_spans: int = 0
    generations: int = 0
    lost_generations: int = 0
    last_status: int | None = None
    last_reason: str = ""
    lost_names: list[str] = field(default_factory=list)


_EXPORT_AUDITS: "OrderedDict[str, _TraceExportAudit]" = OrderedDict()
_EXPORT_AUDIT_LOCK = threading.Lock()
_LAST_EXPORT_STATUS: tuple[int | None, str] = (None, "")


def _remember_status(status: int | None, reason: str = "") -> None:
    global _LAST_EXPORT_STATUS
    _LAST_EXPORT_STATUS = (status, reason[:300])


def _consume_status() -> tuple[int | None, str]:
    global _LAST_EXPORT_STATUS
    status, reason = _LAST_EXPORT_STATUS
    _LAST_EXPORT_STATUS = (None, "")
    return status, reason


def _is_generation(attributes: Mapping[str, Any]) -> bool:
    kind = str(attributes.get(LANGSMITH_SPAN_KIND_ATTRIBUTE) or "").lower()
    return kind == "llm"


def _record_batch(
    spans: Sequence[Any],
    *,
    failed: bool,
    status: int | None = None,
    reason: str = "",
) -> None:
    """Account one export attempt per trace; never raises."""
    try:
        counts: dict[str, tuple[int, int]] = {}
        names: dict[str, list[str]] = {}
        for span in spans:
            context = getattr(span, "context", None)
            trace_id = getattr(context, "trace_id", 0)
            if not isinstance(trace_id, int) or trace_id <= 0:
                continue
            key = _trace_id_text(trace_id)
            attributes = getattr(span, "attributes", None) or {}
            is_generation = _is_generation(attributes)
            total, generations = counts.get(key, (0, 0))
            counts[key] = (total + 1, generations + (1 if is_generation else 0))
            if failed:
                bucket = names.setdefault(key, [])
                name = str(getattr(span, "name", "") or "")
                if name and len(bucket) < 10:
                    bucket.append(name)
        if not counts:
            return
        with _EXPORT_AUDIT_LOCK:
            for key, (total, generations) in counts.items():
                audit = _EXPORT_AUDITS.get(key)
                if audit is None:
                    audit = _TraceExportAudit()
                    _EXPORT_AUDITS[key] = audit
                _EXPORT_AUDITS.move_to_end(key)
                audit.batches += 1
                audit.spans += total
                audit.generations += generations
                if failed:
                    audit.rejected_batches += 1
                    audit.lost_spans += total
                    audit.lost_generations += generations
                    if status is not None:
                        audit.last_status = status
                    if reason:
                        audit.last_reason = reason[:300]
                    bucket = names.get(key) or []
                    room = max(0, 20 - len(audit.lost_names))
                    audit.lost_names.extend(bucket[:room])
            while len(_EXPORT_AUDITS) > _MAX_AUDITED_TRACES:
                _EXPORT_AUDITS.popitem(last=False)
        if failed:
            _LOGGER.warning(
                "LangSmith rejected a span batch: %d span(s), %d llm run(s) not stored "
                "(traces=%s, status=%s, reason=%s, spans=%s)",
                sum(total for total, _ in counts.values()),
                sum(generations for _, generations in counts.values()),
                ",".join(sorted(counts)),
                status if status is not None else "unknown",
                reason[:200],
                ",".join(name for bucket in names.values() for name in bucket),
            )
    except Exception:  # noqa: BLE001 - observability must never break the run
        _LOGGER.debug("LangSmith export audit failed", exc_info=True)


def _audit_for(trace_id: str) -> _TraceExportAudit | None:
    with _EXPORT_AUDIT_LOCK:
        audit = _EXPORT_AUDITS.get(trace_id)
        if audit is None:
            return None
        return _TraceExportAudit(
            batches=audit.batches,
            rejected_batches=audit.rejected_batches,
            spans=audit.spans,
            lost_spans=audit.lost_spans,
            generations=audit.generations,
            lost_generations=audit.lost_generations,
            last_status=audit.last_status,
            last_reason=audit.last_reason,
            lost_names=list(audit.lost_names),
        )


class _AuditingSpanExporter:
    """Span exporter that records what each trace actually delivered."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def export(self, spans: Sequence[Any]) -> Any:
        _remember_status(None, "")
        try:
            result = self._inner.export(spans)
        except Exception:  # noqa: BLE001 - record, then preserve the exporter contract
            status, reason = _consume_status()
            _record_batch(spans, failed=True, status=status, reason=reason)
            raise
        success = getattr(SpanExportResult, "SUCCESS", None)
        failed = success is None or result is not success
        if failed:
            status, reason = _consume_status()
        else:
            status, reason = None, ""
        _record_batch(spans, failed=failed, status=status, reason=reason)
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        force_flush = getattr(self._inner, "force_flush", None)
        return bool(force_flush(timeout_millis)) if callable(force_flush) else True


def _capturing_session(retry: Any) -> Any:
    """Build a requests session that records the status of a rejected OTLP request."""
    import requests
    from requests.adapters import HTTPAdapter

    class _CapturingHTTPAdapter(HTTPAdapter):
        def send(
            self,
            request: Any,
            stream: bool = False,
            timeout: Any = None,
            verify: Any = True,
            cert: Any = None,
            proxies: Any = None,
        ) -> Any:
            response = super().send(
                request,
                stream=stream,
                timeout=timeout,
                verify=verify,
                cert=cert,
                proxies=proxies,
            )
            try:
                status = getattr(response, "status_code", 0)
                if isinstance(status, int) and status >= 400:
                    body = " ".join(str(getattr(response, "text", "")).split())[:300]
                    _remember_status(status, body)
                    _LOGGER.warning(
                        "LangSmith OTLP request rejected: HTTP %s bytes=%s %s",
                        status,
                        len(getattr(request, "body", b"") or b""),
                        body,
                    )
            except Exception:  # noqa: BLE001 - inspecting the response must never fail export
                _LOGGER.debug("LangSmith rejection capture failed", exc_info=True)
            return response

    session = requests.Session()
    adapter = _CapturingHTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _retrying_otlp_exporter(config: SampleConfig) -> Any | None:
    """Return an audited OTLP exporter that retries transient LangSmith rejections."""
    try:
        import os

        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from urllib3.util.retry import Retry
    except Exception:  # noqa: BLE001 - observability must never break the run
        return None
    headers = langsmith_otlp_headers(config)
    endpoint = langsmith_otlp_endpoint(config)
    retry = Retry(
        total=4,
        connect=2,
        read=2,
        status=4,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"POST"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    session = _capturing_session(retry)
    compression: Any = None
    try:
        from opentelemetry.exporter.otlp.proto.http import Compression

        if not (
            os.environ.get("OTEL_EXPORTER_OTLP_TRACES_COMPRESSION")
            or os.environ.get("OTEL_EXPORTER_OTLP_COMPRESSION")
        ):
            compression = Compression.Gzip
    except Exception:  # noqa: BLE001 - uncompressed is still a working exporter
        compression = None
    try:
        if compression is not None:
            exporter = OTLPSpanExporter(
                endpoint=endpoint,
                headers=headers,
                timeout=_OTLP_TIMEOUT_SECONDS,
                compression=compression,
                session=session,
            )
        else:
            exporter = OTLPSpanExporter(
                endpoint=endpoint,
                headers=headers,
                timeout=_OTLP_TIMEOUT_SECONDS,
                session=session,
            )
    except Exception:  # noqa: BLE001 - fall back to the SDK default exporter
        return None
    _LOGGER.info(
        "LangSmith OTLP exporter ready: compression=%s endpoint=%s project=%s workspace=%s agent=%s",
        "gzip" if compression is not None else "none",
        endpoint,
        config.langsmith_project,
        config.langsmith_workspace_id or "-",
        config.langsmith_agent_id or "-",
    )
    return _AuditingSpanExporter(exporter)


class _LangSmithClient:
    """Small client facade used by the exporter for flush and trace URL resolution."""

    def __init__(self, config: SampleConfig, provider: Any) -> None:
        self._config = config
        self._provider = provider
        self._project_id: str = config.langsmith_project_id
        self._project_id_resolved = bool(self._project_id)
        self._lock = threading.Lock()

    def flush(self) -> None:
        force_flush = getattr(self._provider, "force_flush", None)
        if callable(force_flush):
            ok = force_flush(int(_OTLP_TIMEOUT_SECONDS * 1000))
            if ok is False:
                raise RuntimeError("LangSmith OTel provider flush timed out")

    def _headers(self) -> dict[str, str]:
        return langsmith_otlp_headers(self._config)

    def _get_json(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        base = langsmith_api_base(self._config)
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        request = urllib.request.Request(
            f"{base}{path}{query}",
            headers={**self._headers(), "Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def resolve_project_id(self) -> str:
        with self._lock:
            if self._project_id_resolved:
                return self._project_id
            self._project_id_resolved = True
        try:
            if self._config.langsmith_uses_agent_addressing:
                agents = self._get_json("/api/v1/agents")
                items = agents.get("items") if isinstance(agents, Mapping) else agents
                for agent in items or []:
                    if not isinstance(agent, Mapping) or agent.get("id") != self._config.langsmith_agent_id:
                        continue
                    for environment in agent.get("environments") or []:
                        if not isinstance(environment, Mapping):
                            continue
                        name = str(environment.get("environment") or "").lower()
                        if name == self._config.langsmith_agent_environment:
                            project_id = str(environment.get("tracer_session_id") or "")
                            if project_id:
                                self._project_id = project_id
                                return project_id
                return ""
            sessions = self._get_json("/api/v1/sessions", {"name": self._config.langsmith_project, "limit": 1})
            if isinstance(sessions, list) and sessions and isinstance(sessions[0], Mapping):
                self._project_id = str(sessions[0].get("id") or "")
        except Exception as exc:  # noqa: BLE001 - URL resolution is best effort
            _LOGGER.debug("LangSmith project id lookup failed: %s", exc)
            return ""
        return self._project_id

    def get_trace_url(
        self,
        *,
        trace_id: str,
        root_run_id: str,
        resolve: bool = True,
    ) -> str | None:
        if not resolve or not trace_id:
            return None
        project_id = self.resolve_project_id()
        if project_id:
            try:
                payload = self._get_json(
                    f"/api/v2/runs/{root_run_id or trace_id}/url",
                    {"project_id": project_id, "trace_id": trace_id},
                )
                if isinstance(payload, Mapping) and isinstance(payload.get("url"), str):
                    return str(payload["url"])
            except Exception as exc:  # noqa: BLE001 - URL resolution is best effort
                _LOGGER.debug("LangSmith trace URL lookup failed: %s", exc)
        project_url = str(getattr(self._config, "langsmith_ui_base_url", "") or "").rstrip("/")
        if project_url:
            return f"{project_url}/trace/{trace_id}/run/{root_run_id or trace_id}"
        return None


@dataclass
class _LangSmithRuntime:
    """Process-wide LangSmith exporter runtime shared by every run."""

    client: _LangSmithClient
    provider: Any
    tracer: Any


_RUNTIME: _LangSmithRuntime | None = None
_RUNTIME_LOCK = threading.Lock()


def _get_runtime(config: SampleConfig) -> _LangSmithRuntime | None:
    """Return the process-wide LangSmith runtime, creating it once."""
    global _RUNTIME
    if _RUNTIME is not None:
        return _RUNTIME
    if not LANGSMITH_AVAILABLE or TracerProvider is None or BatchSpanProcessor is None:
        return None
    with _RUNTIME_LOCK:
        if _RUNTIME is not None:
            return _RUNTIME
        provider = TracerProvider(
            resource=Resource.create({"service.name": "ran-energy-saving-sample"}),
            id_generator=_RunIdGenerator(),
        )
        exporter = _retrying_otlp_exporter(config)
        if exporter is None:
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

                exporter = _AuditingSpanExporter(
                    OTLPSpanExporter(
                        endpoint=langsmith_otlp_endpoint(config),
                        headers=langsmith_otlp_headers(config),
                        timeout=_OTLP_TIMEOUT_SECONDS,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - observability must never break the run
                _LOGGER.warning("LangSmith exporter unavailable: %s: %s", type(exc).__name__, exc)
                return None
        batch_size = max(1, int(getattr(config, "langsmith_flush_at", 4) or 4))
        provider.add_span_processor(
            BatchSpanProcessor(
                exporter,
                max_export_batch_size=batch_size,
                schedule_delay_millis=_BATCH_SCHEDULE_DELAY_MILLIS,
                export_timeout_millis=int(_OTLP_TIMEOUT_SECONDS * 1000),
            )
        )
        tracer = provider.get_tracer(LANGSMITH_SCOPE_NAME)
        client = _LangSmithClient(config, provider)
        _RUNTIME = _LangSmithRuntime(client=client, provider=provider, tracer=tracer)
        return _RUNTIME


def create_langsmith_exporter(
    config: SampleConfig,
    metadata: LangSmithRunMetadata,
    *,
    parent_trace_id: str | None = None,
    workflow_root_span_id: str | None = None,
    create_workflow_root: bool = False,
) -> "LangSmithSpanExporter | None":
    """Build the exporter of one run, or ``None`` when LangSmith is disabled."""
    if not langsmith_export_active(config):
        return None
    try:
        runtime = _get_runtime(config)
        if runtime is None:
            return None
        return LangSmithSpanExporter(
            runtime=runtime,
            config=config,
            metadata=metadata,
            parent_trace_id=parent_trace_id,
            workflow_root_span_id=workflow_root_span_id,
            create_workflow_root=create_workflow_root,
        )
    except Exception as exc:  # noqa: BLE001 - observability must never break the run
        _LOGGER.warning("LangSmith initialization failed: %s: %s", type(exc).__name__, exc)
        return None


class LangSmithSpanExporter:
    """Translate the Run Explorer span stream of one run into LangSmith runs."""

    def __init__(
        self,
        *,
        runtime: _LangSmithRuntime,
        config: SampleConfig,
        metadata: LangSmithRunMetadata,
        parent_trace_id: str | None = None,
        workflow_root_span_id: str | None = None,
        create_workflow_root: bool = False,
    ) -> None:
        self._runtime = runtime
        self._config = config
        self._metadata = metadata
        self._lock = threading.Lock()
        self._closed = False
        self._finished = False
        self._status = "exporting"
        self._warning: str | None = None
        self._exported = 0
        self._phase_spans: dict[str, Any] = {}
        self._round_spans: dict[int, Any] = {}
        self._span_map: dict[str, Any] = {}
        self._trace_url: str | None = None
        self._span_level = (config.trace_span_level or TRACE_SPAN_LEVEL_FULL).strip().lower()
        self._last_status_span: Mapping[str, object] | None = None
        self._saw_terminal_status = False
        self._max_round = 0
        self._visible_span_id: str = ""
        self._visible_context: Any = None
        self._anchor_span_id: str = ""
        self._workflow_root_span_id: str = ""
        self._creation_span: Any = None
        self._child_context: Any = None
        started = _now_ns()
        trace_id = _valid_trace_id(parent_trace_id)
        anchor_id = _valid_span_id(workflow_root_span_id)
        self._uses_workflow_root = bool(trace_id and (anchor_id or create_workflow_root))
        if self._uses_workflow_root and anchor_id:
            self._workflow_root_span_id = anchor_id
            self._anchor_span_id = anchor_id
            self._trace_id = trace_id
            anchor_context = _workflow_parent_context(trace_id, anchor_id)
        else:
            anchor_context = self._create_root_anchor(
                started,
                trace_id=trace_id,
                workflow_root=create_workflow_root,
            )
        self._start_run_anchor(started, anchor_context)
        self._root = self._runtime.tracer.start_span(
            _run_span_name(metadata),
            context=self._visible_context,
            start_time=started,
            attributes=self._run_root_attributes(metadata),
        )
        root_context = self._root.get_span_context()
        self._root_span_id = _span_id_text(root_context.span_id)
        self._otel_trace_id = _trace_id_text(root_context.trace_id)
        if not self._trace_id:
            self._trace_id = self._otel_trace_id
        self._child_context = self._visible_context
        self._start_creation(started)

    # -- construction helpers -------------------------------------------------------------

    def _create_root_anchor(
        self,
        started: int,
        *,
        trace_id: str,
        workflow_root: bool,
    ) -> Any:
        """Create and immediately export the zero-length root anchor run."""
        if workflow_root:
            name = _workflow_span_name(self._metadata)
            attributes = self._workflow_root_attributes(self._metadata)
        else:
            name = _trace_anchor_span_name(self._metadata)
            attributes = self._root_attributes(self._metadata)
        # A true root span: no synthetic parent. The custom id generator places it in the run's
        # chain trace when one is supplied; without one, the provider picks a random trace id.
        context = Context() if trace_id else _current_parent_context()
        token = _DESIRED_TRACE_ID.set(int(trace_id, 16)) if trace_id else None
        try:
            anchor = self._runtime.tracer.start_span(
                name,
                context=context,
                start_time=started,
                attributes=attributes,
            )
        finally:
            if token is not None:
                _DESIRED_TRACE_ID.reset(token)
        anchor_context = anchor.get_span_context()
        anchor_span_id = _span_id_text(anchor_context.span_id)
        self._anchor_span_id = anchor_span_id
        if workflow_root:
            self._workflow_root_span_id = anchor_span_id
        resolved_trace_id = _trace_id_text(anchor_context.trace_id)
        self._trace_id = trace_id or resolved_trace_id
        self._otel_trace_id = resolved_trace_id
        anchor.end(end_time=started)
        return _workflow_parent_context(self._trace_id, anchor_span_id)

    def _start_run_anchor(self, started: int, anchor_context: Any) -> None:
        """Export one zero-length child of the root anchor and parent observations to it."""
        attributes = self._run_anchor_attributes(self._metadata)
        anchor = self._runtime.tracer.start_span(
            "run opened",
            context=anchor_context,
            start_time=started,
            attributes=attributes,
        )
        self._visible_span_id = _span_id_text(anchor.get_span_context().span_id)
        self._visible_context = set_span_in_context(anchor)
        self._child_context = self._visible_context
        anchor.end(end_time=started)

    def _start_creation(self, started: int) -> None:
        """Open the creation stage: intent, Task-T, validation, send and acceptance."""
        self._creation_span = self._runtime.tracer.start_span(
            _creation_span_name(self._metadata),
            context=self._visible_context,
            start_time=started,
            attributes={**self._container_attributes(stage="creation")},
        )
        self._child_context = set_span_in_context(self._creation_span)

    def _close_creation(self, ended: int) -> None:
        span = self._creation_span
        if span is None:
            return
        self._creation_span = None
        self._child_context = self._visible_context
        span.end(end_time=ended)

    def _is_acceptance(self, span: Mapping[str, object]) -> bool:
        kind = _as_str(span.get("kind"))
        if kind == "task_created":
            return True
        return kind == "status" and _status_state(span) in (
            "TASK_STATE_SUBMITTED",
            "TASK_STATE_WORKING",
        )

    # -- public properties ----------------------------------------------------------------

    @property
    def trace_id(self) -> str:
        """Return the OTel/chain trace id (used for W3C propagation)."""
        return self._trace_id

    @property
    def root_span_id(self) -> str:
        """Return the exported run anchor, used as the parent of outgoing server hops."""
        return self._visible_span_id or self._root_span_id

    @property
    def workflow_root_span_id(self) -> str:
        """Return the chain's workflow anchor span id, empty outside a workflow-root run."""
        return self._workflow_root_span_id

    @property
    def langsmith_trace_id(self) -> str:
        """Return the LangSmith trace/root-run UUID."""
        return langsmith_trace_id_from_span_id(self._anchor_span_id)

    def start_vendor_span(self, name: str, attributes: Mapping[str, object]) -> Any:
        """Start one exported child of the run root for an outbound vendor request."""
        attrs: dict[str, Any] = {str(key): value for key, value in attributes.items()}
        attrs.setdefault(LANGSMITH_SPAN_KIND_ATTRIBUTE, "chain")
        return self._runtime.tracer.start_span(name, context=self._child_context, attributes=attrs)

    # -- span ingestion -------------------------------------------------------------------

    def __call__(self, span: Mapping[str, object]) -> None:
        if self._closed:
            return
        try:
            with self._lock:
                self._observe(span)
                if self._should_export(span):
                    self._export(span)
                elif self._creation_span is not None and self._is_acceptance(span):
                    started = _iso_to_ns(span.get("startedAt"), default=_now_ns())
                    self._close_creation(_span_end_ns(span, started))
        except Exception as exc:  # noqa: BLE001 - observability must never break the run
            self._warning = f"{type(exc).__name__}: {exc}"
            _LOGGER.warning("LangSmith span export failed: %s", exc)

    def _observe(self, span: Mapping[str, object]) -> None:
        kind = _as_str(span.get("kind"))
        if kind == "status" and _status_state(span) in _TERMINAL_STATUS_STATES:
            self._saw_terminal_status = True
        if kind == "correction_applied":
            detail = span.get("detail")
            corrected = _as_str(detail.get("correctedRequest")) if isinstance(detail, Mapping) else ""
            if corrected:
                self._root.set_attribute(f"{LANGSMITH_METADATA_PREFIX}dispatchedRequest", _json_value(corrected))
                self._root.set_attribute(f"{LANGSMITH_METADATA_PREFIX}requestRole", _json_value("blocked_followup"))
        round_number = span.get("round")
        if isinstance(round_number, int) and not isinstance(round_number, bool):
            self._max_round = max(self._max_round, round_number)

    def _should_export(self, span: Mapping[str, object]) -> bool:
        if self._span_level == TRACE_SPAN_LEVEL_FULL:
            return True
        kind = _as_str(span.get("kind"))
        if kind == "status":
            self._last_status_span = span
            return False
        if kind in _ALWAYS_EXPORT_KINDS:
            return True
        if self._span_level == TRACE_SPAN_LEVEL_MINIMAL:
            return False
        if kind in _PHASE_EXPORT_KINDS:
            return True
        return False

    def _export(self, span: Mapping[str, object]) -> None:
        phase = _as_str(span.get("phase")) or "dispatch"
        started = _iso_to_ns(span.get("startedAt"), default=_now_ns())
        ended = _span_end_ns(span, started)
        parent_context = self._parent_context(span, phase, started)
        observation = self._runtime.tracer.start_span(
            _observation_name(span),
            context=parent_context,
            start_time=started,
            attributes=self._attributes(span),
        )
        error = _as_str(span.get("error"))
        if Status is not None and StatusCode is not None and (_as_str(span.get("status"), "ok") == "error" or error):
            try:
                observation.set_status(Status(StatusCode.ERROR, error[:2048]))
            except Exception:  # noqa: BLE001 - status recording is best effort
                pass
        observation.end(end_time=ended)
        span_id = span.get("spanId")
        if isinstance(span_id, str) and span_id:
            self._span_map[span_id] = observation
        self._exported += 1
        if self._creation_span is not None and self._is_acceptance(span):
            self._close_creation(ended)

    def _parent_context(self, span: Mapping[str, object], phase: str, started: int) -> Any:
        if self._span_level != TRACE_SPAN_LEVEL_FULL:
            return self._child_context
        parent_id = span.get("parentSpanId")
        if isinstance(parent_id, str) and parent_id in self._span_map:
            return set_span_in_context(self._span_map[parent_id])
        phase_span = self._phase_spans.get(phase)
        if phase_span is None:
            phase_span = self._runtime.tracer.start_span(
                f"phase · {phase}",
                context=self._child_context,
                start_time=started,
                attributes={**self._container_attributes(phase=phase)},
            )
            self._phase_spans[phase] = phase_span
        round_number = span.get("round")
        if phase == "negotiation" and isinstance(round_number, int) and not isinstance(round_number, bool):
            round_span = self._round_spans.get(round_number)
            if round_span is None:
                round_span = self._runtime.tracer.start_span(
                    f"round {round_number}",
                    context=set_span_in_context(phase_span),
                    start_time=started,
                    attributes={**self._container_attributes(round_number=round_number)},
                )
                self._round_spans[round_number] = round_span
            return set_span_in_context(round_span)
        return set_span_in_context(phase_span)

    # -- attributes -----------------------------------------------------------------------

    def _container_attributes(
        self,
        *,
        phase: str | None = None,
        round_number: int | None = None,
        stage: str | None = None,
    ) -> dict[str, Any]:
        attributes: dict[str, Any] = {LANGSMITH_SPAN_KIND_ATTRIBUTE: "chain"}
        if phase:
            attributes[f"{LANGSMITH_METADATA_PREFIX}phase"] = phase
        if round_number is not None:
            attributes[f"{LANGSMITH_METADATA_PREFIX}round"] = round_number
        if stage:
            attributes[f"{LANGSMITH_METADATA_PREFIX}stage"] = stage
        return attributes

    def _run_anchor_attributes(self, metadata: LangSmithRunMetadata) -> dict[str, Any]:
        attributes = self._run_root_attributes(metadata)
        attributes[LANGSMITH_SPAN_KIND_ATTRIBUTE] = "chain"
        attributes.pop(LANGSMITH_TRACE_NAME_ATTRIBUTE, None)
        return attributes

    def _attributes(self, span: Mapping[str, object]) -> dict[str, Any]:
        kind = _as_str(span.get("kind"))
        run_kind = "llm" if kind == "llm" else ("tool" if kind == "tool" else "chain")
        attributes: dict[str, Any] = {LANGSMITH_SPAN_KIND_ATTRIBUTE: run_kind}
        detail = span.get("detail")
        detail_map = detail if isinstance(detail, Mapping) else {}
        request = detail_map.get("request")
        request_map = request if isinstance(request, Mapping) else {}
        response = detail_map.get("response")
        response_map = response if isinstance(response, Mapping) else {}
        model = _as_str(span.get("model")) or _as_str(response_map.get("model"))
        tokens_value = span.get("tokens")
        if not isinstance(tokens_value, Mapping) or not tokens_value:
            tokens_value = response_map.get("usage")
        usage = _usage_details(tokens_value)
        if run_kind == "llm":
            if model:
                attributes[f"{LANGSMITH_METADATA_PREFIX}ls_model_name"] = model
                attributes[f"{LANGSMITH_METADATA_PREFIX}model"] = model
            _set_gen_ai_attributes(
                attributes,
                response_model=model,
                request_model=_as_str(request_map.get("model")),
                usage=usage,
            )
        elif model:
            attributes[f"{LANGSMITH_METADATA_PREFIX}model"] = model
        if usage:
            attributes[f"{LANGSMITH_METADATA_PREFIX}tokens"] = _json_value(usage)
        capture = bool(getattr(self._config, "langsmith_capture_content", True))
        if capture:
            input_payload, output_payload = _observation_payload(kind, detail_map)
            if input_payload is not None:
                attributes[LANGSMITH_INPUTS_ATTRIBUTE] = _json_value(input_payload)
            if output_payload is not None:
                attributes[LANGSMITH_OUTPUTS_ATTRIBUTE] = _json_value(output_payload)
        metadata = self._observation_metadata(span, detail_map, capture_content=capture)
        for key, value in metadata.items():
            attributes[f"{LANGSMITH_METADATA_PREFIX}{key}"] = _json_value(value)
        status = _as_str(span.get("status"), "ok") or "ok"
        error = _as_str(span.get("error"))
        if status == "error" or error:
            attributes[f"{LANGSMITH_METADATA_PREFIX}error"] = error[:2048]
        return attributes

    def _observation_metadata(
        self,
        span: Mapping[str, object],
        detail: Mapping[str, object],
        *,
        capture_content: bool,
    ) -> dict[str, object]:
        metadata: dict[str, object] = {}
        for key in _STRUCTURAL_FIELDS:
            value = span.get(key)
            if value is not None and value != "":
                metadata[key] = value
        metadata.setdefault("scope.name", LANGSMITH_SCOPE_NAME)
        metadata.setdefault("resourceAttributes.service.name", "ran-energy-saving-sample")
        session_id = self._metadata.chain_id or self._metadata.conversation_id or ""
        if session_id and "thread_id" not in metadata:
            metadata["thread_id"] = session_id
        if capture_content and _as_str(span.get("kind")) not in _PAYLOAD_KINDS and detail:
            metadata["detail"] = dict(detail)
        return metadata

    def _workflow_root_attributes(self, metadata: LangSmithRunMetadata) -> dict[str, Any]:
        attributes: dict[str, Any] = {
            LANGSMITH_TRACE_NAME_ATTRIBUTE: f"{metadata.scenario} · {metadata.protocol or 'a2a'}",
            LANGSMITH_SPAN_KIND_ATTRIBUTE: "chain",
        }
        session_id = metadata.chain_id or metadata.conversation_id
        if session_id:
            attributes[LANGSMITH_SESSION_ID_ATTRIBUTE] = session_id
            attributes[f"{LANGSMITH_METADATA_PREFIX}thread_id"] = session_id
        trace_metadata: dict[str, object] = {
            "scenario": metadata.scenario,
            "chainId": metadata.chain_id,
            "protocol": metadata.protocol,
            "language": metadata.language,
            "caseId": metadata.case_id,
            "caseName": metadata.case_name,
            "batchId": metadata.batch_id,
            "requestRole": metadata.request_role,
            "workflow": True,
        }
        for key, value in trace_metadata.items():
            if value:
                attributes[f"{LANGSMITH_METADATA_PREFIX}{key}"] = _json_value(value)
        return attributes

    def _root_attributes(self, metadata: LangSmithRunMetadata) -> dict[str, Any]:
        attributes: dict[str, Any] = {
            LANGSMITH_TRACE_NAME_ATTRIBUTE: f"{metadata.scenario} · {metadata.protocol or 'a2a'}",
            LANGSMITH_SPAN_KIND_ATTRIBUTE: "chain",
        }
        session_id = metadata.chain_id or metadata.conversation_id
        if session_id:
            attributes[LANGSMITH_SESSION_ID_ATTRIBUTE] = session_id
        trace_metadata: dict[str, object] = {
            "runId": metadata.run_id,
            "scenario": metadata.scenario,
            "chainId": metadata.chain_id,
            "parentRunId": metadata.parent_run_id,
            "conversationId": metadata.conversation_id,
            "language": metadata.language,
            "mode": metadata.mode,
            "protocol": metadata.protocol,
            "transport": metadata.transport,
            "discovery": metadata.discovery,
            "intentMode": metadata.intent_mode,
            "modelMode": metadata.model_mode,
            "modelLabel": metadata.model_label,
            "runMode": metadata.run_mode,
            "sourceKind": metadata.source_kind,
            "caseId": metadata.case_id,
            "caseName": metadata.case_name,
            "batchId": metadata.batch_id,
            "receivedAt": metadata.received_at,
            "userRequest": metadata.user_request[:4096],
            "requestRole": metadata.request_role,
        }
        for key, value in trace_metadata.items():
            if value:
                attributes[f"{LANGSMITH_METADATA_PREFIX}{key}"] = _json_value(value)
        return attributes

    def _run_root_attributes(self, metadata: LangSmithRunMetadata) -> dict[str, Any]:
        attributes: dict[str, Any] = {LANGSMITH_SPAN_KIND_ATTRIBUTE: "chain"}
        session_id = metadata.chain_id or metadata.conversation_id
        if session_id:
            attributes[LANGSMITH_SESSION_ID_ATTRIBUTE] = session_id
        run_metadata: dict[str, object] = {
            "runId": metadata.run_id,
            "scenario": metadata.scenario,
            "chainId": metadata.chain_id,
            "parentRunId": metadata.parent_run_id,
            "conversationId": metadata.conversation_id,
            "language": metadata.language,
            "mode": metadata.mode,
            "protocol": metadata.protocol,
            "transport": metadata.transport,
            "discovery": metadata.discovery,
            "intentMode": metadata.intent_mode,
            "modelMode": metadata.model_mode,
            "modelLabel": metadata.model_label,
            "runMode": metadata.run_mode,
            "sourceKind": metadata.source_kind,
            "caseId": metadata.case_id,
            "caseName": metadata.case_name,
            "batchId": metadata.batch_id,
            "receivedAt": metadata.received_at,
            "userRequest": metadata.user_request[:4096],
            "requestRole": metadata.request_role,
        }
        for key, value in run_metadata.items():
            if value:
                attributes[f"{LANGSMITH_METADATA_PREFIX}{key}"] = _json_value(value)
        return attributes

    # -- finish / snapshot ----------------------------------------------------------------

    def finish(self, *, result: Any | None = None, error: str | None = None) -> None:
        with self._lock:
            if self._closed or self._finished:
                return
            if (
                self._span_level != TRACE_SPAN_LEVEL_FULL
                and self._last_status_span is not None
                and not self._saw_terminal_status
            ):
                try:
                    self._export(self._last_status_span)
                except Exception as exc:  # noqa: BLE001 - observability must never break the run
                    self._warning = f"{type(exc).__name__}: {exc}"
                    _LOGGER.warning("LangSmith final status export failed: %s", exc)
            self._last_status_span = None
            ended = _now_ns()
            self._close_creation(ended)
            for span in self._round_spans.values():
                span.end(end_time=ended)
            for span in self._phase_spans.values():
                span.end(end_time=ended)
            payload = _final_payload(result, error)
            if payload:
                self._root.set_attribute(LANGSMITH_OUTPUTS_ATTRIBUTE, _json_value(payload))
            if self._span_level != TRACE_SPAN_LEVEL_FULL:
                self._root.set_attribute(f"{LANGSMITH_METADATA_PREFIX}rounds", _json_value(self._max_round))
                self._root.set_attribute(
                    f"{LANGSMITH_METADATA_PREFIX}negotiated", _json_value(self._max_round > 0)
                )
            if error:
                try:
                    self._root.set_status(Status(StatusCode.ERROR, error[:2048]))
                except Exception:  # noqa: BLE001 - status recording is best effort
                    pass
                self._root.set_attribute(f"{LANGSMITH_METADATA_PREFIX}error", error[:2048])
            self._root.end(end_time=ended)
            self._finished = True
        try:
            self._runtime.client.flush()
            self._status = "exported"
        except Exception as exc:  # noqa: BLE001 - the run already finished successfully
            self._status = "failed"
            self._warning = f"{type(exc).__name__}: {exc}"
            _LOGGER.warning("LangSmith flush failed: %s", exc)

    def snapshot(self, *, resolve_url: bool = False) -> dict[str, object]:
        with self._lock:
            if resolve_url and (self._trace_url is None or self._finished):
                try:
                    ls_trace_id = self.langsmith_trace_id
                    self._trace_url = self._runtime.client.get_trace_url(
                        trace_id=ls_trace_id,
                        root_run_id=ls_trace_id,
                    )
                except Exception as exc:  # noqa: BLE001 - the trace id is still useful
                    self._warning = self._warning or f"{type(exc).__name__}: {exc}"
            status = self._status
            warning = self._warning
            delivered = self._exported
            rejected_batches = 0
            lost_spans = 0
            lost_generations = 0
            last_status: int | None = None
            audit = _audit_for(self._otel_trace_id)
            if audit is not None:
                delivered = max(audit.spans - audit.lost_spans, 0)
                rejected_batches = audit.rejected_batches
                lost_spans = audit.lost_spans
                lost_generations = audit.lost_generations
                last_status = audit.last_status
                if lost_spans:
                    status = "failed" if self._status == "failed" or delivered <= 0 else "partial"
                    detail = (
                        f"LangSmith rejected {audit.rejected_batches} batch(es): "
                        f"{lost_spans} span(s) were not stored"
                        + (f" (HTTP {audit.last_status})" if audit.last_status is not None else "")
                        + (f": {audit.last_reason}" if audit.last_reason else "")
                    )
                    warning = f"{warning}; {detail}" if warning else detail
            return {
                "enabled": True,
                "backend": TRACE_BACKEND_LANGSMITH,
                "traceId": self.langsmith_trace_id,
                "workflowRootSpanId": self._workflow_root_span_id or None,
                "url": self._trace_url,
                "status": status,
                "warning": warning,
                "exportedSpans": self._exported,
                "deliveredSpans": delivered,
                "rejectedBatches": rejected_batches,
                "lostSpans": lost_spans,
                "lostGenerations": lost_generations,
                "lastRejectStatus": last_status,
            }


def _run_span_name(metadata: LangSmithRunMetadata) -> str:
    protocol = metadata.protocol or "a2a"
    return f"run · {metadata.scenario} · {protocol}"


def _trace_anchor_span_name(metadata: LangSmithRunMetadata) -> str:
    protocol = metadata.protocol or "a2a"
    return f"trace · {metadata.scenario} · {protocol}"


def _creation_span_name(metadata: LangSmithRunMetadata) -> str:
    protocol = metadata.protocol or "a2a"
    return f"creation · {metadata.scenario} · {protocol}"


def _workflow_span_name(metadata: LangSmithRunMetadata) -> str:
    protocol = metadata.protocol or "a2a"
    return f"workflow · {metadata.scenario} · {protocol}"


def _set_gen_ai_attributes(
    attributes: dict[str, Any],
    *,
    response_model: str | None,
    request_model: str | None,
    usage: Mapping[str, int] | None,
) -> None:
    attributes[ATTR_GEN_AI_OPERATION_NAME] = "chat"
    model = response_model or request_model
    if model:
        attributes[ATTR_GEN_AI_RESPONSE_MODEL] = model
    named_model = request_model or model
    if named_model:
        attributes[ATTR_GEN_AI_REQUEST_MODEL] = named_model
    if not usage:
        return
    for key, attribute in (
        ("input", ATTR_GEN_AI_USAGE_INPUT_TOKENS),
        ("output", ATTR_GEN_AI_USAGE_OUTPUT_TOKENS),
        ("total", GEN_AI_USAGE_TOTAL_TOKENS_ATTRIBUTE),
        ("input_cached", GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS_ATTRIBUTE),
    ):
        value = usage.get(key)
        if value is not None:
            attributes[attribute] = value


__all__ = [
    "LANGSMITH_AVAILABLE",
    "LANGSMITH_SCOPE_NAME",
    "LangSmithRunMetadata",
    "LangSmithSpanExporter",
    "create_langsmith_exporter",
    "langsmith_export_active",
    "langsmith_otlp_endpoint",
    "langsmith_otlp_headers",
    "langsmith_trace_id_from_span_id",
]
