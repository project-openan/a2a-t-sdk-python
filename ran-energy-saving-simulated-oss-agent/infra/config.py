"""Unified configuration of the RAN energy-saving ADK sample.

Values resolve as process environment > sample ``.env`` > defaults, the standard dotenv order. A
shell export therefore overrides the file, and the launcher writes the merged values into the
per-run ``.env`` so file readers (the SDK facade, helper scripts) see the same configuration. Model
construction lives in :mod:`infra.model_factory`, so this module stays a pure, injectable value
object.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values

from data_model.run_constants import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    LANGUAGE_EN,
    PROTOCOL_A2A_T,
    SERVER_PROTOCOL_MODES,
    SUPPORTED_LANGUAGES,
)
from infra.tracing.sdk import (
    DEFAULT_SDK_OTLP_PROTOCOL,
    TRACE_SOURCE_ENV_KEY,
    TRACE_SOURCE_LOCAL,
    TRACE_SOURCES,
)

_LOGGER = logging.getLogger(__name__)

#: Model modes.
MODEL_MODE_LIVE = "live"
SUPPORTED_MODEL_MODES = (MODEL_MODE_LIVE,)
ModelMode = Literal["live"]

#: Discovery modes.
DISCOVERY_DIRECT = "direct"
#: Direct A2A surface of a vendor EMS that publishes no AgentCard.
DISCOVERY_EMS = "ems"
SUPPORTED_DISCOVERY_MODES = (DISCOVERY_DIRECT, DISCOVERY_EMS)

#: Transport modes.
TRANSPORT_SSE = "sse"
TRANSPORT_WEBHOOK = "webhook"
SUPPORTED_TRANSPORTS = (TRANSPORT_SSE, TRANSPORT_WEBHOOK)

#: Intent handling. ``processed`` puts the business intent layer before the protocol mapping;
#: ``raw`` keeps the previous direct-text behavior.
INTENT_MODE_PROCESSED = "processed"
INTENT_MODE_RAW = "raw"
SUPPORTED_INTENT_MODES = (INTENT_MODE_PROCESSED, INTENT_MODE_RAW)

#: Where the decision agent gets the per-run facts (original request, dispatched Task-T, earlier
#: turns, decision basis, policy). ``dynamic`` puts them in an ADK instruction, which is not part
#: of the replayed session history; ``prompt`` keeps the legacy per-turn prompt. ``prompt`` is the
#: rollback switch for a prompt-behaviour regression.
DECISION_INSTRUCTION_MODE_DYNAMIC = "dynamic"
DECISION_INSTRUCTION_MODE_PROMPT = "prompt"
SUPPORTED_DECISION_INSTRUCTION_MODES = (
    DECISION_INSTRUCTION_MODE_DYNAMIC,
    DECISION_INSTRUCTION_MODE_PROMPT,
)
DEFAULT_DECISION_INSTRUCTION_MODE = DECISION_INSTRUCTION_MODE_DYNAMIC

#: Conversation fields a pure A2A follow-up carries.
PURE_FOLLOWUP_BOTH = "both"
PURE_FOLLOWUP_TASK = "task"
PURE_FOLLOWUP_CONTEXT = "context"

#: Hop a standard A2A (``pure``) client takes. ``direct`` calls an external A2A server; ``ems``
#: calls the vendor directly so a plain Create/Modify/answer sequence addresses the vendor's own
#: Task. The hop is deployment-level and validated at startup.
PURE_HOP_DIRECT = "direct"
PURE_HOP_EMS = "ems"
SUPPORTED_PURE_HOPS = (PURE_HOP_DIRECT, PURE_HOP_EMS)
DEFAULT_PURE_HOP = PURE_HOP_DIRECT

#: RPC method of a pure A2A request. ``auto`` follows the peer AgentCard: a peer that advertises
#: ``capabilities.streaming`` gets ``message/stream`` on an SSE run, everything else gets one
#: non-streaming ``message/send``. ``stream``/``send`` remain explicit conformance overrides for
#: tests; the sample itself never needs to set one.
PURE_MESSAGE_AUTO = "auto"
PURE_MESSAGE_STREAM = "stream"
PURE_MESSAGE_SEND = "send"
SUPPORTED_PURE_MESSAGE_MODES = (PURE_MESSAGE_AUTO, PURE_MESSAGE_STREAM, PURE_MESSAGE_SEND)
DEFAULT_PURE_MESSAGE_MODE = PURE_MESSAGE_AUTO

#: ``.env`` keys.
MODEL_MODE_ENV_KEY = "A2AT_SAMPLE_MODEL_MODE"
LANGUAGE_ENV_KEY = "A2AT_LANGUAGE"
HOST_ENV_KEY = "A2AT_SAMPLE_HOST"
PORT_ENV_KEY = "A2AT_SAMPLE_PORT"
WEBHOOK_HOST_ENV_KEY = "A2AT_SAMPLE_WEBHOOK_HOST"
WEBHOOK_PORT_ENV_KEY = "A2AT_SAMPLE_WEBHOOK_PORT"
WEBHOOK_TOKEN_ENV_KEY = "A2AT_SAMPLE_WEBHOOK_TOKEN"
WEBHOOK_IDLE_TIMEOUT_ENV_KEY = "A2AT_SAMPLE_WEBHOOK_IDLE_TIMEOUT"
WEBHOOK_PUBLIC_URL_ENV_KEY = "A2AT_SAMPLE_WEBHOOK_PUBLIC_URL"
WEBHOOK_TLS_CERT_ENV_KEY = "A2AT_SAMPLE_WEBHOOK_TLS_CERT"
WEBHOOK_TLS_KEY_ENV_KEY = "A2AT_SAMPLE_WEBHOOK_TLS_KEY"
WEBHOOK_AUTH_CREDENTIALS_ENV_KEY = "A2AT_SAMPLE_WEBHOOK_AUTH_CREDENTIALS"
ADK_MODEL_PROVIDER_ENV_KEY = "ADK_MODEL_PROVIDER"
ADK_MODEL_NAME_ENV_KEY = "ADK_MODEL_NAME"
ADK_MODEL_API_BASE_ENV_KEY = "ADK_MODEL_API_BASE"
ADK_MODEL_API_KEY_ENV_KEY = "ADK_MODEL_API_KEY"
#: Whether ADK may put a response schema and tools into the same model request. Only a
#: tool-bearing agent is affected: the two OSS agents declare no tools, so the setting is inert
#: for them until one is added.
ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS_ENV_KEY = "ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS"
DISCOVERY_ENV_KEY = "A2AT_SAMPLE_DISCOVERY"
TRANSPORT_ENV_KEY = "A2AT_SAMPLE_TRANSPORT"
INTENT_MODE_ENV_KEY = "A2AT_SAMPLE_INTENT_MODE"
DECISION_INSTRUCTION_MODE_ENV_KEY = "A2AT_SAMPLE_DECISION_INSTRUCTION_MODE"

#: Trace detail exported to Langfuse. ``full`` exports every span, ``phase`` keeps the key
#: protocol/LLM/tool spans plus one representative per phase, and ``minimal`` keeps only LLM/tool
#: spans and the final result. The Web UI timeline always keeps every span.
TRACE_SPAN_LEVEL_FULL = "full"
TRACE_SPAN_LEVEL_PHASE = "phase"
TRACE_SPAN_LEVEL_MINIMAL = "minimal"
SUPPORTED_TRACE_SPAN_LEVELS = (
    TRACE_SPAN_LEVEL_FULL,
    TRACE_SPAN_LEVEL_PHASE,
    TRACE_SPAN_LEVEL_MINIMAL,
)
DEFAULT_TRACE_SPAN_LEVEL = TRACE_SPAN_LEVEL_PHASE
TRACE_SPAN_LEVEL_ENV_KEY = "A2AT_SAMPLE_TRACE_SPAN_LEVEL"
#: Trace source of the A2A-T path. ``local`` (default) keeps only the sample envelope;
#: ``both`` adds the A2A-T SDK's own protocol spans. See :mod:`infra.tracing.sdk`.
SDK_OTLP_ENDPOINT_ENV_KEY = "A2AT_SAMPLE_SDK_OTLP_ENDPOINT"
SDK_OTLP_PROTOCOL_ENV_KEY = "A2AT_SAMPLE_SDK_OTLP_PROTOCOL"
SUPPORTED_SDK_OTLP_PROTOCOLS = ("grpc", "http", "http/protobuf")
#: Private PEM bundle trusted by every outbound HTTPS stack of the sample. The stacks read
#: different variables (``requests`` -> ``REQUESTS_CA_BUNDLE``, ``httpx`` -> ``SSL_CERT_FILE``, the
#: OTel exporter and the tester read-back have their own keys), so the launcher fans this one key
#: out with :func:`export_ca_bundle_env`. An explicitly exported variable always wins.
CA_BUNDLE_ENV_KEY = "A2AT_SAMPLE_CA_BUNDLE"
CA_BUNDLE_DERIVED_KEYS: tuple[str, ...] = (
    "REQUESTS_CA_BUNDLE",
    "SSL_CERT_FILE",
    "OTEL_EXPORTER_OTLP_CERTIFICATE",
    "LANGFUSE_CACERT",
)
#: Directory of the run transcripts, EMS wire logs and the UI/SQLite history.
RUNS_DIR_ENV_KEY = "A2AT_SAMPLE_RUNS_DIR"
#: Hop a standard A2A client takes: ``direct`` (external A2A server) or ``ems`` (vendor direct).
PURE_HOP_ENV_KEY = "A2AT_SAMPLE_PURE_HOP"
PURE_MESSAGE_MODE_ENV_KEY = "A2AT_SAMPLE_PURE_MESSAGE_MODE"
HTTP_TIMEOUT_ENV_KEY = "A2AT_SAMPLE_HTTP_TIMEOUT_SECONDS"
LLM_TIMEOUT_ENV_KEY = "A2AT_SAMPLE_LLM_TIMEOUT_SECONDS"
LLM_MAX_ATTEMPTS_ENV_KEY = "A2AT_SAMPLE_LLM_MAX_ATTEMPTS"
#: Length of one local operator-decision window. The run keeps waiting after it expires; only an
#: explicit decision sends a protocol message.
MANUAL_DECISION_TIMEOUT_ENV_KEY = "A2AT_SAMPLE_MANUAL_DECISION_TIMEOUT_SECONDS"
#: Long-running downstream task tracking: ``auto`` enables it for the real EMS webhook hop.
#: Seconds the client keeps the initial synchronous stream before handing the task to the tracker.
#: UI poll interval while a long-running downstream Task is tracked.
TASK_POLL_INTERVAL_ENV_KEY = "A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS"
#: Silence after which the EMS transport hands a non-terminal Task to background tracking.
EMS_POLL_AFTER_ENV_KEY = "A2AT_SAMPLE_EMS_POLL_AFTER_SECONDS"
#: Faster poll interval while the engineer page still watches the run.
EMS_STATE_POLL_ENV_KEY = "A2AT_SAMPLE_EMS_STATE_POLL_SECONDS"
#: Whether a client run keeps polling a Task the flow left incomplete (off by default).
LONG_TASK_TRACKING_ENV_KEY = "A2AT_SAMPLE_LONG_TASK_TRACKING"
CLIENT_DB_ENV_KEY = "A2AT_SAMPLE_CLIENT_DB"
CLIENT_MEMORY_TURNS_ENV_KEY = "A2AT_SAMPLE_CLIENT_MEMORY_TURNS"
ADK_SESSION_RETENTION_DAYS_ENV_KEY = "A2AT_SAMPLE_ADK_SESSION_RETENTION_DAYS"
#: Lowest guaranteed throughput (Mbps) the client accepts without a human. Unset means no floor.
CLIENT_MIN_THROUGHPUT_ENV_KEY = "A2AT_SAMPLE_CLIENT_MIN_THROUGHPUT_MBPS"
AUTH_TOKEN_ENV_KEY = "A2AT_SAMPLE_AUTH_TOKEN"
SERVER_AUTH_TOKEN_ENV_KEY = "A2AT_SAMPLE_SERVER_AUTH_TOKEN"
#: Interaction protocol mode (``a2a-t`` / ``a2a`` / ``both``). The launcher also writes it into the
#: per-run ``.env``; manual starts must read the same file instead of only ``os.environ``.
PROTOCOL_MODE_ENV_KEY = "A2AT_SAMPLE_PROTOCOL_MODE"
#: Recovery window for a run left ``running`` by a dead process; an older snapshot is not resumed.
TASK_RETENTION_DAYS_ENV_KEY = "A2AT_SAMPLE_TASK_RETENTION_DAYS"

#: Trace export backend of a client run. ``langsmith`` is the default; ``langfuse`` keeps the
#: legacy exporter selectable. See :mod:`infra.tracing.langsmith` / :mod:`infra.tracing.langfuse`.
TRACE_BACKEND_ENV_KEY = "A2AT_SAMPLE_TRACE_BACKEND"
TRACE_BACKEND_LANGSMITH = "langsmith"
TRACE_BACKEND_LANGFUSE = "langfuse"
SUPPORTED_TRACE_BACKENDS = (TRACE_BACKEND_LANGSMITH, TRACE_BACKEND_LANGFUSE)
DEFAULT_TRACE_BACKEND = TRACE_BACKEND_LANGSMITH

#: LangSmith observability of the client run (see :mod:`infra.tracing.langsmith`).
LANGSMITH_API_KEY_ENV_KEY = "LANGSMITH_API_KEY"
LANGSMITH_ENDPOINT_ENV_KEY = "LANGSMITH_ENDPOINT"
LANGSMITH_WORKSPACE_ID_ENV_KEY = "LANGSMITH_WORKSPACE_ID"
LANGSMITH_AGENT_ID_ENV_KEY = "LANGSMITH_AGENT_ID"
LANGSMITH_AGENT_ENVIRONMENT_ENV_KEY = "LANGSMITH_AGENT_ENVIRONMENT"
LANGSMITH_PROJECT_ENV_KEY = "LANGSMITH_PROJECT"
#: Sample-owned project id used by the tester read-back and the trace URL lookup; LangSmith has no
#: standard variable for the numeric project id.
LANGSMITH_PROJECT_ID_ENV_KEY = "A2AT_SAMPLE_LANGSMITH_PROJECT_ID"
LANGSMITH_UI_BASE_URL_ENV_KEY = "A2AT_SAMPLE_LANGSMITH_UI_BASE_URL"
LANGSMITH_ENABLED_ENV_KEY = "A2AT_SAMPLE_LANGSMITH_ENABLED"
LANGSMITH_CAPTURE_CONTENT_ENV_KEY = "A2AT_SAMPLE_LANGSMITH_CAPTURE_CONTENT"
LANGSMITH_FLUSH_AT_ENV_KEY = "LANGSMITH_FLUSH_AT"
LANGSMITH_FLUSH_AT_LOWER_BOUND = 1
LANGSMITH_FLUSH_AT_UPPER_BOUND = 32

#: Langfuse observability of the client run (see :mod:`infra.tracing.langfuse`).
LANGFUSE_PUBLIC_KEY_ENV_KEY = "LANGFUSE_PUBLIC_KEY"
LANGFUSE_SECRET_KEY_ENV_KEY = "LANGFUSE_SECRET_KEY"
LANGFUSE_BASE_URL_ENV_KEY = "LANGFUSE_BASE_URL"
#: Browser-facing Langfuse UI base URL. It differs from ``LANGFUSE_BASE_URL`` when the SDK reports
#: through a proxy while the browser opens the Langfuse UI directly (or through another relay).
LANGFUSE_UI_BASE_URL_ENV_KEY = "A2AT_SAMPLE_LANGFUSE_UI_BASE_URL"
LANGFUSE_ENABLED_ENV_KEY = "A2AT_SAMPLE_LANGFUSE_ENABLED"
LANGFUSE_CAPTURE_CONTENT_ENV_KEY = "A2AT_SAMPLE_LANGFUSE_CAPTURE_CONTENT"
LANGFUSE_ENVIRONMENT_ENV_KEY = "A2AT_SAMPLE_LANGFUSE_ENVIRONMENT"
#: Spans per OTLP export request. OTel's batch processor groups spans by count and this key is the
#: request-size lever: the egress proxy rejects a body above 1 MB with a 403 the batch processor
#: cannot retry. Concurrent tester runs merge spans from several runs, and an ADK ``llm`` span
#: carries the system instruction, tool declarations and the whole conversation, so it is far
#: larger than the ~34 KB slot-extraction span the old cap was sized on. The SDK reads the same
#: key, but the exporter passes the value explicitly, so this is the single owner.
LANGFUSE_FLUSH_AT_ENV_KEY = "LANGFUSE_FLUSH_AT"
LANGFUSE_FLUSH_AT_LOWER_BOUND = 1
LANGFUSE_FLUSH_AT_UPPER_BOUND = 32

#: Vendor EMS integration (``A2AT_SAMPLE_DISCOVERY=ems``). Both endpoints are full URLs; a host
#: alone no longer derives them, so a deployment has exactly one spelling of its surface.
EMS_A2A_BASE_ENV_KEY = "A2AT_SAMPLE_EMS_A2A_BASE"
EMS_TOKEN_URL_ENV_KEY = "A2AT_SAMPLE_EMS_TOKEN_URL"
EMS_TOKEN_USER_ENV_KEY = "A2AT_SAMPLE_EMS_TOKEN_USER"
EMS_TOKEN_VALUE_ENV_KEY = "A2AT_SAMPLE_EMS_TOKEN_VALUE"
EMS_VERIFY_TLS_ENV_KEY = "A2AT_SAMPLE_EMS_VERIFY_TLS"
EMS_IDLE_TIMEOUT_ENV_KEY = "A2AT_SAMPLE_EMS_IDLE_TIMEOUT_SECONDS"
EMS_READ_AFTER_SEND_ENV_KEY = "A2AT_SAMPLE_EMS_READ_AFTER_SEND"
#: Whether a real-EMS propose without ``templateUri`` is typed from its body heading. The vendor
#: omits the field on the proposal that continues a negotiation; without this the run fails hard.
EMS_INFER_NEGOTIATION_KIND_ENV_KEY = "A2AT_SAMPLE_EMS_INFER_NEGOTIATION_KIND"
EMS_REQUEST_TIMEOUT_ENV_KEY = "A2AT_SAMPLE_EMS_REQUEST_TIMEOUT_SECONDS"
#: Budget of one ``message:send`` (Create / Modify / negotiation answer). The vendor's Create can
#: take 200+ seconds; GET/poll/cancel keep the shorter request timeout.
EMS_SEND_TIMEOUT_ENV_KEY = "A2AT_SAMPLE_EMS_SEND_TIMEOUT_SECONDS"
#: Region the deployment serves. A real-EMS run overrides the scenario region with it.
EMS_REGION_ENV_KEY = "A2AT_SAMPLE_EMS_REGION"
#: Whether the raw EMS exchange is written to ``runs/<runId>/wire.jsonl``.
EMS_WIRE_LOG_ENV_KEY = "A2AT_SAMPLE_EMS_WIRE_LOG"

#: Defaults matching ``env.example``.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
#: Web UI port. It is a launcher concern, but keeping it next to the other defaults stops the
#: launcher, the module docstrings and the tests from drifting apart.
DEFAULT_UI_PORT = 8080
#: Terminal long-task bindings are kept this long for post-mortem and then deleted.
DEFAULT_TASK_RETENTION_DAYS = 7
DEFAULT_WEBHOOK_PORT = 9000
DEFAULT_WEBHOOK_TOKEN = "demo-webhook-token"

#: Backstop idle timeout of a webhook phase; it must not end a phase before the client budget, so
#: it follows the HTTP budget by default.
DEFAULT_WEBHOOK_IDLE_TIMEOUT = int(DEFAULT_HTTP_TIMEOUT_SECONDS)

#: Long-running task tracking of a downstream hop.
#: Settle window of a NON-STREAMING EMS call (``message:send``): after it the client stops waiting
#: and hands the subscription to background tracking. A streaming caller (``message:stream``) has no
#: deadline: the Task stays in the foreground until the vendor asks a question, reaches a terminal
#: state, or the caller disconnects. This value is not a task lifetime.
#: How often the Web UI polls the remote Task while a days-long run is still executing with no
#: page watching. Two minutes is enough to reattach safely: the run is kept alive by its own
#: tracker (or by EMS pushes), and every poll is charged to the same quota bucket as the sends.
DEFAULT_TASK_POLL_INTERVAL_SECONDS = 120.0
#: Seconds after the reply before the transport hands a non-terminal Task to background tracking.
#: The vendor EMS often sends its first status push ~20 s after the reply; a shorter window ended
#: the webhook phase (and released its subscription) before that push arrived.
DEFAULT_EMS_POLL_AFTER_SECONDS = 120.0
#: Faster poll interval while the engineer page is still subscribed to the run. The vendor EMS
#: counts a poll against the same ``api quotaControl`` bucket as ``message:send``; a 5 s cadence
#: per tracked run (plus the Modify picker) exhausted it and produced HTTP 429 on the send.
DEFAULT_EMS_STATE_POLL_SECONDS = 15.0

#: Live LLM budget of one call (SDK structured calls and ADK LiteLlm turns). A local live smoke
#: observed a 58s validation and a >90s accept validation; the yellow zone then saw one
#: ``task_t_slot_extraction`` take 116.7s of the old 120s budget, so 180s keeps headroom for the
#: long tail while the 300s client budget still covers the gate plus ADK agent turns.
DEFAULT_LLM_TIMEOUT_SECONDS = 180.0

#: Live SDK LLM attempt limit per retryable step (the SDK accepts 1..10).
DEFAULT_LLM_MAX_ATTEMPTS = 1

#: One local operator-decision window. Expiry only updates the page; the run keeps waiting.
DEFAULT_MANUAL_DECISION_TIMEOUT_SECONDS = 300.0

#: Inclusive bounds of ``A2AT_SAMPLE_LLM_MAX_ATTEMPTS`` (mirrors the SDK's clamping bounds).
LLM_MAX_ATTEMPTS_LOWER_BOUND = 1
LLM_MAX_ATTEMPTS_UPPER_BOUND = 10

#: Recent conversation turns injected into the next client run.
DEFAULT_CLIENT_MEMORY_TURNS = 6

#: Days the client keeps a decision-agent session as an audit record before the sweep removes it.
DEFAULT_ADK_SESSION_RETENTION_DAYS = 7

#: Vendor EMS defaults. The A2A stream sends heartbeat comments every 15 s; the client treats a
#: two-minute window without a ``data:`` frame as idle and switches to task polling. The vendor
#: EMS can take over a minute to send its first push, and a shorter window turned that ordinary
#: wait into an early downgrade to polling. The window is wider than one heartbeat because
#: heartbeats do not count as progress.
DEFAULT_EMS_IDLE_TIMEOUT_SECONDS = 120.0
DEFAULT_EMS_REQUEST_TIMEOUT_SECONDS = 120.0
#: A vendor Create has been observed at 200+ seconds; the send budget is separate from polling.
DEFAULT_EMS_SEND_TIMEOUT_SECONDS = 300.0
#: Polling faster than this spends the EMS quota bucket on observations instead of requests.
#: The vendor's request handling is slow (Create has been observed at 200+ seconds); a 30 s poll
#: cadence avoids piling requests onto a busy EMS while a long task runs.
DEFAULT_EMS_POLL_INTERVAL_SECONDS = 30.0

#: The region of the 910 test environment is intentionally not a default. A real-EMS run must
#: configure it explicitly. The example requests
#: do name sites the vendor serves (``BTS59005G101_246_11_8``, ``NRDT_Peru_102_63_21_15``,
#: ``LTE_81255_Lampsite``, ``LTE_RF_1039``), because the EMS rejects any other site.

DEFAULT_ADK_MODEL_PROVIDER = "litellm"
DEFAULT_ADK_MODEL_NAME = "openai/mass/volcengine/deepseek-v4.1-flash"
DEFAULT_ADK_MODEL_API_BASE = "http://127.0.0.1:31943/v1"
DEFAULT_ADK_MODEL_API_KEY = "not-needed"

#: ``auto`` keeps ADK's provider detection; ``true``/``false`` force the capability. Qwen-compatible
#: endpoints reject a request that carries both tools and ``response_format``, so they set ``false``
#: and ADK exposes the schema through the synthetic ``set_model_response`` tool instead.
ADK_OUTPUT_SCHEMA_WITH_TOOLS_AUTO = "auto"
ADK_OUTPUT_SCHEMA_WITH_TOOLS_TRUE = "true"
ADK_OUTPUT_SCHEMA_WITH_TOOLS_FALSE = "false"
SUPPORTED_ADK_OUTPUT_SCHEMA_WITH_TOOLS = (
    ADK_OUTPUT_SCHEMA_WITH_TOOLS_AUTO,
    ADK_OUTPUT_SCHEMA_WITH_TOOLS_TRUE,
    ADK_OUTPUT_SCHEMA_WITH_TOOLS_FALSE,
)
DEFAULT_ADK_OUTPUT_SCHEMA_WITH_TOOLS = ADK_OUTPUT_SCHEMA_WITH_TOOLS_AUTO

#: LangSmith endpoint and defaults of the client observability export.
DEFAULT_LANGSMITH_ENDPOINT = "https://api.smith.langchain.com"
DEFAULT_LANGSMITH_PROJECT = "default"
DEFAULT_LANGSMITH_FLUSH_AT = 4

#: Langfuse Cloud endpoint and environment label of the client observability export.
DEFAULT_LANGFUSE_BASE_URL = "https://us.cloud.langfuse.com"
DEFAULT_LANGFUSE_UI_BASE_URL = "https://us.cloud.langfuse.com"
DEFAULT_LANGFUSE_ENVIRONMENT = "demo"
#: The SDK default is 512 spans per request, which cannot fit the proxy's 1 MB body limit once
#: content capture is on. 8 was still observed to cross 1 MB when a tester batch runs cases
#: concurrently (each merged ADK ``llm`` span is much larger than the slot-extraction estimate),
#: so 4 halves the worst-case body; ``LANGFUSE_FLUSH_AT=1`` remains the escape hatch.
DEFAULT_LANGFUSE_FLUSH_AT = 4

#: Sample root (the directory that owns ``runs/``). Relative runs directories resolve here.
SAMPLE_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNS_DIR = SAMPLE_ROOT / "runs"


def _resolved_dir(values: dict[str, str | None], key: str, default: Path) -> str:
    """Resolve one directory key; a relative value is relative to the sample root."""
    raw_value = _env_value(values, key, str(default))
    path = Path(raw_value).expanduser()
    if not path.is_absolute():
        path = SAMPLE_ROOT / path
    return str(path.resolve())


def _pure_hop(values: dict[str, str | None], discovery: str) -> str:
    """Resolve the hop of a standard A2A request, rejecting an unsupported value.

    A vendor-EMS deployment defaults to the EMS hop: the OSS Agent is the only client layer, so
    the EMS Task is the only Task. An external direct deployment defaults to the direct hop.
    """
    explicit = _env_value(values, PURE_HOP_ENV_KEY, "").strip().lower()
    if explicit:
        value = explicit
    elif discovery == DISCOVERY_EMS:
        value = PURE_HOP_EMS
    else:
        value = PURE_HOP_DIRECT
    if value not in SUPPORTED_PURE_HOPS:
        raise ValueError(
            f"Unsupported {PURE_HOP_ENV_KEY}: {value}; expected one of {SUPPORTED_PURE_HOPS}"
        )
    return value


def _pure_message_mode(values: dict[str, str | None]) -> str:
    """Resolve the pure A2A RPC method, rejecting an unsupported value.

    ``auto`` is the default: the client picks the method from the peer AgentCard's streaming
    capability, so a streaming peer uses the live event stream and a peer without streaming
    support gets ``message/send``. ``send``/``stream`` exist only as explicit conformance
    overrides; the deployment transport no longer decides this hop.
    """
    value = _env_value(values, PURE_MESSAGE_MODE_ENV_KEY, DEFAULT_PURE_MESSAGE_MODE).lower()
    if value not in SUPPORTED_PURE_MESSAGE_MODES:
        raise ValueError(
            f"Unsupported {PURE_MESSAGE_MODE_ENV_KEY}: {value}; "
            f"expected one of {SUPPORTED_PURE_MESSAGE_MODES}"
        )
    return value


#: Prefixes of the keys the sample owns. A shell export with one of these prefixes overrides the
#: source ``.env``; the launcher also merges them into the per-run ``.env`` so every file reader
#: (the SDK facade, helper scripts) sees the same effective value.
SAMPLE_ENV_PREFIXES = ("A2AT_", "ADK_", "LANGFUSE_", "OTEL_")


def merge_sample_process_env(values: Mapping[str, str]) -> dict[str, str]:
    """Overlay every sample-prefixed process variable on a ``.env`` mapping.

    The process environment wins over the file, matching the standard dotenv semantics and the
    sample's precedence rule: CLI arguments > shell environment > per-run ``.env`` > source
    ``.env`` > defaults. Keys outside the sample prefixes (``PATH`` and friends) are never copied.
    """
    merged = dict(values)
    for key, value in os.environ.items():
        if value.strip() and key.startswith(SAMPLE_ENV_PREFIXES):
            merged[key] = value
    return merged


def export_ca_bundle_env(ca_bundle: str) -> tuple[str, ...]:
    """Export one resolved CA bundle to every outbound HTTPS stack of this process.

    ``requests`` (the OTel export and the tester read-back) reads ``REQUESTS_CA_BUNDLE``,
    ``httpx`` (the Langfuse SDK) reads ``SSL_CERT_FILE``, and the OTel exporter and the tester CLI
    also accept their own keys. A variable already present in the environment is left alone: the
    explicit setting is the escape hatch and matches the sample's precedence rule.

    Returns the keys actually written, so the launcher can log the effect.
    """
    if not ca_bundle:
        return ()
    applied: list[str] = []
    for key in CA_BUNDLE_DERIVED_KEYS:
        if os.environ.get(key, "").strip():
            continue
        os.environ[key] = ca_bundle
        applied.append(key)
    return tuple(applied)


def _env_value(values: dict[str, str | None], key: str, default: str) -> str:
    """Resolve one key: process environment, then the ``.env`` values, then a default."""
    for candidate in (os.environ.get(key), values.get(key)):
        if candidate is not None and str(candidate).strip():
            return str(candidate).strip()
    return default


def _env_choice(
    values: dict[str, str | None],
    key: str,
    default: str,
    supported: tuple[str, ...],
    *,
    lower: bool = False,
) -> str:
    """Resolve one enumerated key and reject an unsupported value.

    Every enum-config key reports the same error shape, so a field note can grep one message.
    ``lower`` matches the keys the sample documents as case-insensitive.
    """
    value = _env_value(values, key, default)
    if lower:
        value = value.lower()
    if value not in supported:
        raise ValueError(f"Unsupported {key}: {value}; expected one of {supported}")
    return value


def _langfuse_key(values: dict[str, str | None], key: str) -> str:
    """Resolve one Langfuse key and drop accidental wrapping quotes.

    ``dotenv_values`` already unquotes a file value, but a Windows shell export keeps its quotes
    (``set LANGFUSE_SECRET_KEY="sk-..."``). Those two characters travel inside the OTLP Basic
    credential, and Langfuse answers HTTP 401 "Invalid credentials" for a key that looks correct
    in every log. A Langfuse key never contains quotes, so dropping them is safe.
    """
    value = _env_value(values, key, "")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        _LOGGER.warning("%s is wrapped in %s quotes; stripping them", key, value[0])
        return value[1:-1].strip()
    return value


def _env_int(values: dict[str, str | None], key: str, default: int) -> int:
    """Resolve one integer key, raising a readable error on invalid input."""
    raw_value = _env_value(values, key, str(default))
    try:
        return int(raw_value)
    except ValueError as exc:
        raise ValueError(f"Invalid integer value for {key}: {raw_value}") from exc


def _env_float(values: dict[str, str | None], key: str, default: float) -> float:
    """Resolve one float key, raising a readable error on invalid input."""
    raw_value = _env_value(values, key, str(default))
    try:
        return float(raw_value)
    except ValueError as exc:
        raise ValueError(f"Invalid numeric value for {key}: {raw_value}") from exc


def _positive_seconds(values: dict[str, str | None], key: str, default: float) -> float:
    """Resolve one strictly positive, finite duration in seconds."""
    value = _env_float(values, key, default)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"Invalid duration for {key}: {value:g}; expected a positive number of seconds")
    return value


def _non_negative_int(values: dict[str, str | None], key: str, default: int) -> int:
    """Resolve one non-negative integer key, raising a readable error on invalid input."""
    value = _env_int(values, key, default)
    if value < 0:
        raise ValueError(f"Invalid value for {key}: {value}; expected a non-negative integer")
    return value


def _positive_int(values: dict[str, str | None], key: str, default: int) -> int:
    """Resolve one strictly positive integer key."""
    value = _env_int(values, key, default)
    if value < 1:
        raise ValueError(f"Invalid value for {key}: {value}; expected a positive integer")
    return value


def _llm_max_attempts(values: dict[str, str | None]) -> int:
    """Resolve the live LLM attempt limit, validated against the inclusive SDK bounds."""
    value = _env_int(values, LLM_MAX_ATTEMPTS_ENV_KEY, DEFAULT_LLM_MAX_ATTEMPTS)
    if not LLM_MAX_ATTEMPTS_LOWER_BOUND <= value <= LLM_MAX_ATTEMPTS_UPPER_BOUND:
        raise ValueError(
            f"Invalid value for {LLM_MAX_ATTEMPTS_ENV_KEY}: {value}; expected "
            f"{LLM_MAX_ATTEMPTS_LOWER_BOUND}..{LLM_MAX_ATTEMPTS_UPPER_BOUND}"
        )
    return value


def _langfuse_flush_at(values: dict[str, str | None]) -> int:
    """Resolve the OTLP batch size, validated against the bounds the exporter supports."""
    value = _env_int(values, LANGFUSE_FLUSH_AT_ENV_KEY, DEFAULT_LANGFUSE_FLUSH_AT)
    if not LANGFUSE_FLUSH_AT_LOWER_BOUND <= value <= LANGFUSE_FLUSH_AT_UPPER_BOUND:
        raise ValueError(
            f"Invalid value for {LANGFUSE_FLUSH_AT_ENV_KEY}: {value}; expected "
            f"{LANGFUSE_FLUSH_AT_LOWER_BOUND}..{LANGFUSE_FLUSH_AT_UPPER_BOUND}"
        )
    return value


def _langsmith_flush_at(values: dict[str, str | None]) -> int:
    """Resolve the LangSmith OTLP batch size, validated against the exporter bounds."""
    value = _env_int(values, LANGSMITH_FLUSH_AT_ENV_KEY, DEFAULT_LANGSMITH_FLUSH_AT)
    if not LANGSMITH_FLUSH_AT_LOWER_BOUND <= value <= LANGSMITH_FLUSH_AT_UPPER_BOUND:
        raise ValueError(
            f"Invalid value for {LANGSMITH_FLUSH_AT_ENV_KEY}: {value}; expected "
            f"{LANGSMITH_FLUSH_AT_LOWER_BOUND}..{LANGSMITH_FLUSH_AT_UPPER_BOUND}"
        )
    return value


def _env_bool(values: dict[str, str | None], key: str, default: bool) -> bool:
    """Resolve one boolean key (``1/true/yes/on`` and ``0/false/no/off``)."""
    raw_value = _env_value(values, key, "true" if default else "false").lower()
    if raw_value in ("1", "true", "yes", "on"):
        return True
    if raw_value in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value for {key}: {raw_value}")


def _optional_positive_float(values: dict[str, str | None], key: str) -> float | None:
    """Resolve an optional strictly positive number; unset means ``None``."""
    raw_value = os.environ.get(key)
    if raw_value is None or not str(raw_value).strip():
        raw_value = values.get(key)
    if raw_value is None or not str(raw_value).strip():
        return None
    value = _env_float(values, key, 0.0)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"Invalid value for {key}: {value:g}; expected a positive number")
    return value


def _env_optional_bool(values: dict[str, str | None], key: str) -> bool | None:
    """Resolve a tri-state key: unset means "auto", otherwise a validated boolean."""
    raw_value = os.environ.get(key)
    if raw_value is None or not str(raw_value).strip():
        raw_value = values.get(key)
    if raw_value is None or not str(raw_value).strip():
        return None
    return _env_bool(values, key, True)


def _webhook_auth_credentials(values: dict[str, str | None]) -> str:
    """Resolve the receiver's Basic-auth credentials (``user:password``), empty when unset."""
    raw_value = _env_value(values, WEBHOOK_AUTH_CREDENTIALS_ENV_KEY, "")
    if raw_value and ":" not in raw_value:
        raise ValueError(f"Invalid value for {WEBHOOK_AUTH_CREDENTIALS_ENV_KEY}; expected user:password")
    return raw_value


def _resolved_optional_path(values: dict[str, str | None], key: str) -> str | None:
    """Resolve one optional path key; a relative value is relative to the sample root.

    This matches ``_resolved_dir`` and ``_resolved_file``: every file key of the sample has one
    path policy, so a launch script can name a path relative to the sample root.
    """
    raw_value = _env_value(values, key, "")
    if not raw_value:
        return None
    path = Path(raw_value).expanduser()
    if not path.is_absolute():
        path = SAMPLE_ROOT / path
    return str(path.resolve())


def _resolved_file(values: dict[str, str | None], key: str) -> str:
    """Resolve one optional readable file key; relative paths are relative to the sample root.

    A missing bundle would otherwise surface much later as an SSL error inside an export or a
    read-back, so the launcher fails before starting any process.
    """
    raw_value = _env_value(values, key, "")
    if not raw_value:
        return ""
    path = Path(raw_value).expanduser()
    if not path.is_absolute():
        path = SAMPLE_ROOT / path
    path = path.resolve()
    if not path.is_file():
        raise ValueError(f"Invalid value for {key}: {raw_value}; file not found at {path}")
    return str(path)


@dataclass(frozen=True)
class SampleConfig:
    """Resolved sample configuration.

    Attributes:
        model_mode: always ``live``; kept for run metadata.
        language: Process-level language (``en-US`` / ``zh-CN``).
        host: Sample bind host.
        port: Sample bind port.
        webhook_host: Webhook receiver bind host; use a reachable LAN address for a real EMS.
        webhook_port: Webhook receiver bind port (``0`` selects an ephemeral port).
        webhook_token: Push token checked by the webhook receiver.
        webhook_idle_timeout: Webhook idle backstop timeout in seconds.
        webhook_public_url: callback URL registered with the server instead of the bind address
            (the real EMS requires https and reaches the client through a gateway address).
        webhook_tls_cert: PEM certificate of the receiver's TLS listener; empty serves plain http.
        webhook_tls_key: private key matching ``webhook_tls_cert``.
        webhook_auth_credentials: ``user:password`` the pushed requests must carry as Basic auth;
            empty accepts any caller with the push token.
        ca_bundle: absolute path of the private PEM bundle the launcher exports to every outbound
            HTTPS stack (requests, httpx, OTel, tester read-back); empty keeps the default trust
            store. Relative values resolve against the sample root.
        adk_model_provider: ADK model provider name. Only ``litellm`` is implemented; any other
            value fails model construction instead of being silently ignored.
        adk_model_name: LiteLlm model id.
        adk_model_api_base: OpenAI-compatible endpoint of the ADK model.
        adk_model_api_key: API key of the ADK model endpoint.
        adk_model_output_schema_with_tools: ``auto`` / ``true`` / ``false``; controls whether ADK
            may send a response schema together with tools. ``false`` makes ADK expose the schema
            through the ``set_model_response`` tool, which Qwen-compatible endpoints require. ADK
            only consults this capability when the agent declares tools, so it has no effect while
            the sample's agents are tool-free.
        discovery: Discovery mode (``direct`` / ``ems``).
        transport: Event transport (``sse`` / ``webhook``).
        intent_mode: Intent handling (``processed`` / ``raw``).
        decision_instruction_mode: Where the decision agent gets the per-run facts
            (``dynamic`` = ADK instruction, not replayed in session history; ``prompt`` = legacy
            per-turn prompt).
        trace_span_level: Langfuse export detail (``full`` / ``phase`` / ``minimal``); the Web UI
            timeline is unaffected.
        http_timeout_seconds: Client HTTP budget of one A2A request, in seconds.
            for the real EMS webhook hop when the Task database is configured.
            the task, before the client hands it to background tracking. A streaming caller ignores
            it.
        long_task_tracking: Whether a client run keeps polling a Task the flow left incomplete
            (``A2AT_SAMPLE_LONG_TASK_TRACKING``). Off by default: the run then ends as
            ``incomplete`` at the flow boundary instead of polling the remote agent.
        task_poll_interval_seconds: How often the UI polls a remote Task that is still executing.
        ems_poll_after_silence: Seconds without an EMS status event before the transport hands a
            non-terminal Task to background tracking instead of waiting for its stream.
        ems_state_poll_interval: Faster poll interval while an engineer page is subscribed to the
            run; the detached tracker uses ``task_poll_interval_seconds``.
        defer_to_tracker: Whether a process-owned run manager keeps the Task in the background.
            Set by ``RunManager``; the CLI leaves it off so its flow still waits for the terminal
            state.
        llm_timeout_seconds: Live LLM budget of one call (SDK structured call or ADK turn), in seconds.
        llm_max_attempts: Live SDK LLM attempt limit per retryable step.
        client_db_path: SQLite path of the client conversation/run store; a relative value
            resolves against the sample root. ``None`` keeps the client state in memory only.
        client_memory_turns: Recent conversation turns injected into the next run's prompts.
        adk_session_retention_days: Days a decision-agent session is kept as an audit record before
            the sweep removes it.
        client_min_throughput_mbps: Lowest guaranteed throughput the client accepts without a
            human; ``None`` means no floor.
        runs_dir: directory of run transcripts, EMS wire logs and the UI history.
        pure_hop: hop of a standard A2A request (``direct`` external A2A server / ``ems`` vendor).
        auth_token: bearer token required by the Web UI API; empty keeps it open
            (loopback-only deployments).
        server_auth_token: bearer token the client presents to a direct-discovery A2A server;
            empty sends no Authorization header.
        protocol_mode: interaction protocol mode (``a2a-t`` / ``a2a`` / ``both``).
        task_retention_days: recovery window of a ``running`` run whose owning process died; an
            older snapshot is marked interrupted instead of being resumed.
        ems_a2a_base: full A2A surface URL of a vendor EMS (``.../a2a/json``); required by the
            ``ems`` discovery mode and used as the static AgentCard interface.
        ems_token_url: session/token endpoint of the vendor EMS.
        ems_token_user: northbound user name presented to the token endpoint.
        ems_token_value: password presented to the token endpoint; never logged or traced.
        ems_verify_tls: whether the EMS calls verify TLS certificates; ``False`` by default because
            the test environment uses a self-signed certificate.
        ems_idle_timeout: seconds without a ``data:`` frame before the client leaves the SSE stream
            and polls the task instead. Heartbeats do not reset this window.
        ems_read_after_send: whether a negotiation response keeps reading its stream for the next
            proposal (the vendor opens a new negotiation id on the same context id).
        ems_infer_negotiation_kind: whether a real-EMS propose without ``templateUri`` is typed
            from the opening heading of its body (the vendor omits the field on a continuation
            proposal). A body without a known heading still fails.
        ems_request_timeout: per-request budget of one EMS GET/poll/cancel/token call.
        ems_send_timeout: budget of one ``message:send`` (Create / Modify / answer); the vendor's
            Create has been observed at 200+ seconds.
        ems_poll_interval: seconds between task polls while waiting for a terminal state.
        ems_region: region the vendor EMS serves; when set, it overrides the scenario region.
        ems_wire_log: whether the raw EMS exchange is written to ``wire.jsonl``.
        langfuse_public_key: Langfuse public key; with the secret key it enables the client export.
        langfuse_secret_key: Langfuse secret key; never logged or traced.
        langfuse_base_url: Langfuse Cloud or self-hosted API base URL; may point at a reporting
            proxy in a restricted network.
        langfuse_ui_base_url: browser-facing Langfuse UI base URL, used only for the
            "Open in Langfuse" link. It defaults to Langfuse Cloud and may differ from the API
            base URL when the SDK reports through a proxy.
        langfuse_enabled: explicit on/off switch; ``None`` enables when both keys are present.
        langfuse_capture_content: whether prompt/response text is sent, or only metadata.
        langfuse_environment: Langfuse environment label (``demo`` by default).
        langfuse_flush_at: spans per OTLP request; it bounds the request body, which the egress
            proxy rejects above 1 MB (one LLM span is ~34 KB with content capture on).
    """

    model_mode: ModelMode
    language: str
    host: str
    port: int
    webhook_port: int
    webhook_token: str
    webhook_idle_timeout: int
    adk_model_provider: str
    adk_model_name: str
    adk_model_api_base: str
    adk_model_api_key: str
    adk_model_output_schema_with_tools: str = DEFAULT_ADK_OUTPUT_SCHEMA_WITH_TOOLS
    discovery: str = DISCOVERY_DIRECT
    transport: str = TRANSPORT_WEBHOOK
    intent_mode: str = INTENT_MODE_PROCESSED
    decision_instruction_mode: str = DEFAULT_DECISION_INSTRUCTION_MODE
    trace_span_level: str = DEFAULT_TRACE_SPAN_LEVEL
    trace_backend: str = DEFAULT_TRACE_BACKEND
    trace_source: str = TRACE_SOURCE_LOCAL
    sdk_otlp_endpoint: str = ""
    sdk_otlp_protocol: str = DEFAULT_SDK_OTLP_PROTOCOL
    webhook_host: str = DEFAULT_HOST
    webhook_public_url: str = ""
    webhook_tls_cert: str = ""
    webhook_tls_key: str = ""
    webhook_auth_credentials: str = ""
    ca_bundle: str = ""
    http_timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS
    long_task_tracking: bool = False
    task_poll_interval_seconds: float = DEFAULT_TASK_POLL_INTERVAL_SECONDS
    ems_poll_after_silence: float = DEFAULT_EMS_POLL_AFTER_SECONDS
    ems_state_poll_interval: float = DEFAULT_EMS_STATE_POLL_SECONDS
    defer_to_tracker: bool = False
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS
    llm_max_attempts: int = DEFAULT_LLM_MAX_ATTEMPTS
    manual_decision_timeout_seconds: float = DEFAULT_MANUAL_DECISION_TIMEOUT_SECONDS
    client_db_path: str | None = None
    client_memory_turns: int = DEFAULT_CLIENT_MEMORY_TURNS
    adk_session_retention_days: int = DEFAULT_ADK_SESSION_RETENTION_DAYS
    client_min_throughput_mbps: float | None = None
    runs_dir: str = str(DEFAULT_RUNS_DIR)
    pure_hop: str = DEFAULT_PURE_HOP
    pure_message_mode: str = DEFAULT_PURE_MESSAGE_MODE
    auth_token: str = ""
    server_auth_token: str = ""
    protocol_mode: str = PROTOCOL_A2A_T
    task_retention_days: int = DEFAULT_TASK_RETENTION_DAYS
    ems_a2a_base: str = ""
    ems_token_url: str = ""
    ems_token_user: str = ""
    ems_token_value: str = ""
    ems_verify_tls: bool = False
    ems_idle_timeout: float = DEFAULT_EMS_IDLE_TIMEOUT_SECONDS
    ems_read_after_send: bool = True
    ems_infer_negotiation_kind: bool = True
    ems_request_timeout: float = DEFAULT_EMS_REQUEST_TIMEOUT_SECONDS
    ems_send_timeout: float = DEFAULT_EMS_SEND_TIMEOUT_SECONDS
    ems_poll_interval: float = DEFAULT_EMS_POLL_INTERVAL_SECONDS
    ems_region: str = ""
    ems_wire_log: bool = True
    langsmith_api_key: str = ""
    langsmith_endpoint: str = DEFAULT_LANGSMITH_ENDPOINT
    langsmith_workspace_id: str = ""
    langsmith_agent_id: str = ""
    langsmith_agent_environment: str = ""
    langsmith_project: str = DEFAULT_LANGSMITH_PROJECT
    langsmith_project_id: str = ""
    langsmith_ui_base_url: str = ""
    langsmith_enabled: bool | None = None
    langsmith_capture_content: bool = True
    langsmith_flush_at: int = DEFAULT_LANGSMITH_FLUSH_AT
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = DEFAULT_LANGFUSE_BASE_URL
    langfuse_ui_base_url: str = DEFAULT_LANGFUSE_UI_BASE_URL
    langfuse_enabled: bool | None = None
    langfuse_capture_content: bool = True
    langfuse_environment: str = DEFAULT_LANGFUSE_ENVIRONMENT
    langfuse_flush_at: int = DEFAULT_LANGFUSE_FLUSH_AT

    @property
    def langsmith_configured(self) -> bool:
        """Return whether the LangSmith export is enabled and has an API key."""
        if self.langsmith_enabled is False:
            return False
        return bool(self.langsmith_api_key)

    @property
    def langsmith_uses_agent_addressing(self) -> bool:
        """Return whether the destination is addressed by LangSmith agent id and environment."""
        return bool(self.langsmith_agent_id or self.langsmith_agent_environment)

    @property
    def langfuse_configured(self) -> bool:
        """Return whether the client Langfuse export is enabled and has both keys."""
        if self.langfuse_enabled is False:
            return False
        return bool(self.langfuse_public_key and self.langfuse_secret_key)

    @property
    def model_label(self) -> str:
        """Return the model-mode label shown by the CLI and the Web UI."""
        return f"live ({self.adk_model_name})"


def load_config(*, env_path: Path | None = None) -> SampleConfig:
    """Load the sample configuration from ``.env`` (defaults to ``$CWD/.env``).

    A process environment variable always wins over the file value, then the file value wins over
    the built-in default. This is what makes ``export ADK_MODEL_NAME=...`` in a launcher script
    effective even when the source ``.env`` names another model.

    Raises:
        ValueError: when ``A2AT_SAMPLE_MODEL_MODE``, ``A2AT_LANGUAGE``,
            ``ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS``, a port, a timeout, the LLM attempt limit, a
            discovery / transport / intent-mode / protocol-mode / pure-message-mode key, or
            ``A2AT_SAMPLE_CA_BUNDLE`` names a file that does not exist.
    """
    resolved = env_path or Path.cwd() / ".env"
    values: dict[str, str | None] = dict(dotenv_values(resolved)) if resolved.exists() else {}

    # Kept inline so the type checker narrows the only supported value to ``Literal["live"]``.
    model_mode = _env_value(values, MODEL_MODE_ENV_KEY, MODEL_MODE_LIVE)
    if model_mode not in SUPPORTED_MODEL_MODES:
        raise ValueError(f"Unsupported {MODEL_MODE_ENV_KEY}: {model_mode}; expected one of {SUPPORTED_MODEL_MODES}")

    language = _env_choice(values, LANGUAGE_ENV_KEY, LANGUAGE_EN, SUPPORTED_LANGUAGES)

    discovery = _env_choice(values, DISCOVERY_ENV_KEY, DISCOVERY_DIRECT, SUPPORTED_DISCOVERY_MODES)

    pure_hop = _pure_hop(values, discovery)
    if pure_hop == PURE_HOP_EMS and discovery != DISCOVERY_EMS:
        raise ValueError(
            f"{PURE_HOP_ENV_KEY}=ems requires {DISCOVERY_ENV_KEY}=ems; a direct standard A2A "
            "client cannot use the ems hop"
        )
    if pure_hop == PURE_HOP_DIRECT and discovery == DISCOVERY_EMS:
        raise ValueError(
            f"{PURE_HOP_ENV_KEY}=direct is the external A2A hop and cannot be combined with "
            f"{DISCOVERY_ENV_KEY}=ems; omit the key to call the vendor directly"
        )
    transport = _env_choice(values, TRANSPORT_ENV_KEY, TRANSPORT_WEBHOOK, SUPPORTED_TRANSPORTS)

    protocol_mode = _env_choice(
        values, PROTOCOL_MODE_ENV_KEY, PROTOCOL_A2A_T, SERVER_PROTOCOL_MODES, lower=True
    )

    # A2A-T sends the operator's own text to the SDK; the ADK intent layer is display-only and
    # costs one full model turn per run, so it is opt-in rather than the default.
    intent_mode = _env_choice(values, INTENT_MODE_ENV_KEY, INTENT_MODE_RAW, SUPPORTED_INTENT_MODES)

    decision_instruction_mode = _env_choice(
        values,
        DECISION_INSTRUCTION_MODE_ENV_KEY,
        DEFAULT_DECISION_INSTRUCTION_MODE,
        SUPPORTED_DECISION_INSTRUCTION_MODES,
        lower=True,
    )

    trace_span_level = _env_choice(
        values, TRACE_SPAN_LEVEL_ENV_KEY, DEFAULT_TRACE_SPAN_LEVEL, SUPPORTED_TRACE_SPAN_LEVELS, lower=True
    )

    trace_backend = _env_choice(
        values, TRACE_BACKEND_ENV_KEY, DEFAULT_TRACE_BACKEND, SUPPORTED_TRACE_BACKENDS, lower=True
    )

    langsmith_agent_id = _env_value(values, LANGSMITH_AGENT_ID_ENV_KEY, "").strip()
    langsmith_agent_environment = _env_value(values, LANGSMITH_AGENT_ENVIRONMENT_ENV_KEY, "").strip().lower()
    if bool(langsmith_agent_id) != bool(langsmith_agent_environment):
        missing = (
            LANGSMITH_AGENT_ENVIRONMENT_ENV_KEY if langsmith_agent_id else LANGSMITH_AGENT_ID_ENV_KEY
        )
        raise ValueError(
            f"LangSmith agent addressing needs both {LANGSMITH_AGENT_ID_ENV_KEY} and "
            f"{LANGSMITH_AGENT_ENVIRONMENT_ENV_KEY}; missing {missing}"
        )

    trace_source = _env_choice(
        values, TRACE_SOURCE_ENV_KEY, TRACE_SOURCE_LOCAL, TRACE_SOURCES, lower=True
    )
    sdk_otlp_protocol = _env_choice(
        values,
        SDK_OTLP_PROTOCOL_ENV_KEY,
        DEFAULT_SDK_OTLP_PROTOCOL,
        SUPPORTED_SDK_OTLP_PROTOCOLS,
        lower=True,
    )
    sdk_otlp_endpoint = _env_value(values, SDK_OTLP_ENDPOINT_ENV_KEY, "").strip().rstrip("/")

    ems_a2a_base = _env_value(values, EMS_A2A_BASE_ENV_KEY, "")
    ems_token_url = _env_value(values, EMS_TOKEN_URL_ENV_KEY, "")
    ems_token_user = _env_value(values, EMS_TOKEN_USER_ENV_KEY, "")
    ems_token_value = _env_value(values, EMS_TOKEN_VALUE_ENV_KEY, "")
    if discovery == DISCOVERY_EMS:
        missing = [
            key
            for key, value in (
                (EMS_A2A_BASE_ENV_KEY, ems_a2a_base),
                (EMS_TOKEN_URL_ENV_KEY, ems_token_url),
                (EMS_TOKEN_USER_ENV_KEY, ems_token_user),
                (EMS_TOKEN_VALUE_ENV_KEY, ems_token_value),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"EMS discovery requires {', '.join(missing)}; set them in the .env used by the run")

    adk_model_name = _env_value(values, ADK_MODEL_NAME_ENV_KEY, DEFAULT_ADK_MODEL_NAME)
    adk_model_api_base = _env_value(values, ADK_MODEL_API_BASE_ENV_KEY, DEFAULT_ADK_MODEL_API_BASE)
    adk_model_api_key = _env_value(values, ADK_MODEL_API_KEY_ENV_KEY, DEFAULT_ADK_MODEL_API_KEY)
    output_schema_with_tools = _env_choice(
        values,
        ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS_ENV_KEY,
        DEFAULT_ADK_OUTPUT_SCHEMA_WITH_TOOLS,
        SUPPORTED_ADK_OUTPUT_SCHEMA_WITH_TOOLS,
        lower=True,
    )
    manual_decision_timeout = _positive_seconds(
        values, MANUAL_DECISION_TIMEOUT_ENV_KEY, DEFAULT_MANUAL_DECISION_TIMEOUT_SECONDS
    )

    return SampleConfig(
        model_mode=model_mode,
        language=language,
        host=_env_value(values, HOST_ENV_KEY, DEFAULT_HOST),
        port=_env_int(values, PORT_ENV_KEY, DEFAULT_PORT),
        webhook_host=_env_value(values, WEBHOOK_HOST_ENV_KEY, DEFAULT_HOST),
        webhook_port=_env_int(values, WEBHOOK_PORT_ENV_KEY, DEFAULT_WEBHOOK_PORT),
        webhook_token=_env_value(values, WEBHOOK_TOKEN_ENV_KEY, DEFAULT_WEBHOOK_TOKEN),
        webhook_idle_timeout=_env_int(values, WEBHOOK_IDLE_TIMEOUT_ENV_KEY, DEFAULT_WEBHOOK_IDLE_TIMEOUT),
        webhook_public_url=_env_value(values, WEBHOOK_PUBLIC_URL_ENV_KEY, ""),
        webhook_tls_cert=_env_value(values, WEBHOOK_TLS_CERT_ENV_KEY, ""),
        webhook_tls_key=_env_value(values, WEBHOOK_TLS_KEY_ENV_KEY, ""),
        webhook_auth_credentials=_webhook_auth_credentials(values),
        ca_bundle=_resolved_file(values, CA_BUNDLE_ENV_KEY),
        adk_model_provider=_env_value(values, ADK_MODEL_PROVIDER_ENV_KEY, DEFAULT_ADK_MODEL_PROVIDER),
        adk_model_name=adk_model_name,
        adk_model_api_base=adk_model_api_base,
        adk_model_api_key=adk_model_api_key,
        adk_model_output_schema_with_tools=output_schema_with_tools,
        discovery=discovery,
        transport=transport,
        intent_mode=intent_mode,
        decision_instruction_mode=decision_instruction_mode,
        trace_span_level=trace_span_level,
        trace_backend=trace_backend,
        trace_source=trace_source,
        sdk_otlp_endpoint=sdk_otlp_endpoint,
        sdk_otlp_protocol=sdk_otlp_protocol,
        http_timeout_seconds=_positive_seconds(values, HTTP_TIMEOUT_ENV_KEY, DEFAULT_HTTP_TIMEOUT_SECONDS),
        long_task_tracking=_env_bool(values, LONG_TASK_TRACKING_ENV_KEY, False),
        task_poll_interval_seconds=_positive_seconds(
            values, TASK_POLL_INTERVAL_ENV_KEY, DEFAULT_TASK_POLL_INTERVAL_SECONDS
        ),
        ems_poll_after_silence=_positive_seconds(
            values, EMS_POLL_AFTER_ENV_KEY, DEFAULT_EMS_POLL_AFTER_SECONDS
        ),
        ems_state_poll_interval=_positive_seconds(
            values, EMS_STATE_POLL_ENV_KEY, DEFAULT_EMS_STATE_POLL_SECONDS
        ),
        llm_timeout_seconds=_positive_seconds(values, LLM_TIMEOUT_ENV_KEY, DEFAULT_LLM_TIMEOUT_SECONDS),
        llm_max_attempts=_llm_max_attempts(values),
        manual_decision_timeout_seconds=manual_decision_timeout,
        client_db_path=_resolved_optional_path(values, CLIENT_DB_ENV_KEY),
        client_memory_turns=_non_negative_int(values, CLIENT_MEMORY_TURNS_ENV_KEY, DEFAULT_CLIENT_MEMORY_TURNS),
        adk_session_retention_days=_positive_int(
            values, ADK_SESSION_RETENTION_DAYS_ENV_KEY, DEFAULT_ADK_SESSION_RETENTION_DAYS
        ),
        client_min_throughput_mbps=_optional_positive_float(values, CLIENT_MIN_THROUGHPUT_ENV_KEY),
        runs_dir=_resolved_dir(values, RUNS_DIR_ENV_KEY, DEFAULT_RUNS_DIR),
        pure_hop=pure_hop,
        pure_message_mode=_pure_message_mode(values),
        auth_token=_env_value(values, AUTH_TOKEN_ENV_KEY, "").strip(),
        server_auth_token=_env_value(values, SERVER_AUTH_TOKEN_ENV_KEY, "").strip(),
        protocol_mode=protocol_mode,
        task_retention_days=_positive_int(
            values, TASK_RETENTION_DAYS_ENV_KEY, DEFAULT_TASK_RETENTION_DAYS
        ),
        ems_a2a_base=ems_a2a_base.rstrip("/"),
        ems_token_url=ems_token_url,
        ems_token_user=ems_token_user,
        ems_token_value=ems_token_value,
        ems_verify_tls=_env_bool(values, EMS_VERIFY_TLS_ENV_KEY, False),
        ems_idle_timeout=_positive_seconds(values, EMS_IDLE_TIMEOUT_ENV_KEY, DEFAULT_EMS_IDLE_TIMEOUT_SECONDS),
        ems_read_after_send=_env_bool(values, EMS_READ_AFTER_SEND_ENV_KEY, True),
        ems_infer_negotiation_kind=_env_bool(values, EMS_INFER_NEGOTIATION_KIND_ENV_KEY, True),
        ems_request_timeout=_positive_seconds(values, EMS_REQUEST_TIMEOUT_ENV_KEY, DEFAULT_EMS_REQUEST_TIMEOUT_SECONDS),
        ems_send_timeout=_positive_seconds(values, EMS_SEND_TIMEOUT_ENV_KEY, DEFAULT_EMS_SEND_TIMEOUT_SECONDS),
        ems_region=_env_value(values, EMS_REGION_ENV_KEY, "").strip(),
        ems_wire_log=_env_bool(values, EMS_WIRE_LOG_ENV_KEY, True),
        langsmith_api_key=_langfuse_key(values, LANGSMITH_API_KEY_ENV_KEY),
        langsmith_endpoint=_env_value(
            values, LANGSMITH_ENDPOINT_ENV_KEY, DEFAULT_LANGSMITH_ENDPOINT
        ).rstrip("/"),
        langsmith_workspace_id=_env_value(values, LANGSMITH_WORKSPACE_ID_ENV_KEY, "").strip(),
        langsmith_agent_id=langsmith_agent_id,
        langsmith_agent_environment=langsmith_agent_environment,
        langsmith_project=_env_value(
            values, LANGSMITH_PROJECT_ENV_KEY, DEFAULT_LANGSMITH_PROJECT
        ).strip(),
        langsmith_project_id=_env_value(values, LANGSMITH_PROJECT_ID_ENV_KEY, "").strip(),
        langsmith_ui_base_url=_env_value(values, LANGSMITH_UI_BASE_URL_ENV_KEY, "").strip().rstrip("/"),
        langsmith_enabled=_env_optional_bool(values, LANGSMITH_ENABLED_ENV_KEY),
        langsmith_capture_content=_env_bool(values, LANGSMITH_CAPTURE_CONTENT_ENV_KEY, True),
        langsmith_flush_at=_langsmith_flush_at(values),
        langfuse_public_key=_langfuse_key(values, LANGFUSE_PUBLIC_KEY_ENV_KEY),
        langfuse_secret_key=_langfuse_key(values, LANGFUSE_SECRET_KEY_ENV_KEY),
        langfuse_base_url=_env_value(values, LANGFUSE_BASE_URL_ENV_KEY, DEFAULT_LANGFUSE_BASE_URL).rstrip("/"),
        langfuse_ui_base_url=_env_value(
            values, LANGFUSE_UI_BASE_URL_ENV_KEY, DEFAULT_LANGFUSE_UI_BASE_URL
        ).rstrip("/"),
        langfuse_enabled=_env_optional_bool(values, LANGFUSE_ENABLED_ENV_KEY),
        langfuse_capture_content=_env_bool(values, LANGFUSE_CAPTURE_CONTENT_ENV_KEY, True),
        langfuse_environment=_env_value(
            values, LANGFUSE_ENVIRONMENT_ENV_KEY, DEFAULT_LANGFUSE_ENVIRONMENT
        ),
        langfuse_flush_at=_langfuse_flush_at(values),
    )
