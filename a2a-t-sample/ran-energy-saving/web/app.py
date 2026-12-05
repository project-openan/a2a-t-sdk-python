"""Lightweight Web UI of the RAN energy-saving client (design §10).

The Starlette app observes and steers the client flow, it never re-implements protocol logic:

* ``GET /`` serves the presentation page and ``/static`` its assets;
* ``POST /api/runs`` starts one background client run (one concurrent run, a second start is 409);
* ``GET /api/runs/{id}/events`` streams the normalized events, ``decision_requested`` prompts and
  the ``finished`` outcome as Server-Sent Events;
* ``POST /api/runs/{id}/decisions`` submits a :class:`~shared.models.NegotiationDecision` to the
  manual provider (404 for an unknown run, 409 when no decision is pending);
* ``GET /api/runs/{id}`` returns the status, result and transcript;
* ``POST /api/runs/{id}/cancel`` cancels the running Task (presentation UI), best effort on the
  remote side and always on the local run;
* ``POST /api/runs/{id}/trace`` ingests the cross-process server spans (local token, envelope
  validation, broadcast; re-sent producer spans are deduplicated by original ``spanId``).

The language is process-level and read-only: it comes from the sample configuration and is exposed
through ``GET /api/meta`` (design D18).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from langfuse_export.config import Config as LangfuseConfig
from langfuse_export.config import ConfigError as LangfuseConfigError
from langfuse_export.config import load_config as load_langfuse_config
from ossagent.business.run_spec import RunCatalog
from ossagent.business.scenario import (
    PURE_PROTOCOL_SCENARIOS,
    resolve_example_request,
    resolve_modify_request,
)
from ossagent.runtime.client_runtime import MODE_AUTO
from ossagent.runtime.ems_client import EmsConfigError, EmsError
from ossagent.runtime.service import (
    UI_MODES,
    ClientRuntimeLike,
    RunConflictError,
    RunManager,
    RunState,
    RuntimeFactory,
)
from ossagent.runtime.store import ClientStore, read_client_run_detail
from shared.config import (
    DISCOVERY_DIRECT,
    DISCOVERY_EMS,
    PURE_HOP_EMS,
    SUPPORTED_DISCOVERY_MODES,
    SUPPORTED_INTENT_MODES,
    SUPPORTED_TRANSPORTS,
    TRANSPORT_SSE,
    TRANSPORT_WEBHOOK,
    SampleConfig,
)
from shared.http_security import (
    UI_TOKEN_COOKIE,
    BearerAuthMiddleware,
    install_health_routes,
    install_metrics_route,
    sqlite_ready,
    validate_bind_security,
)
from shared.run_constants import (
    BRAND_ORANGE,
    DEMO_PROTOCOLS,
    PROTOCOL_A2A_T,
    PROTOCOL_PURE,
    SUPPORTED_BRANDS,
    SUPPORTED_PROTOCOLS,
)
from shared.trace import (
    PHASE_TASK_MODIFY,
    PHASES,
    SCHEMA_VERSION,
    set_global_sink,
)
from shared.trace_propagation import TracePropagationMiddleware
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from testing.corpus.catalog import CaseCatalog
from testing.tester import build_tester_routes

from web.ems_tasks import (
    MODIFIABLE_STATES,
    _pure_run_mapping,
    build_ems_task_routes,
    read_task,
)
from web.request_source import request_source
from web.run_routes import build_run_routes
from web.status_routes import build_status_routes

_LOGGER = logging.getLogger("ran_energy_saving.web")

#: Trace ingest path; it is exempt from the user bearer and authenticated by the trace token.
TRACE_INGEST_PATH_PATTERN: Final[re.Pattern[str]] = re.compile(r"/api/runs/[^/]+/trace")

#: Static directory of the presentation page served to an audience.
PRESENTATION_DIR: Final[Path] = Path(__file__).resolve().parent / "presentation"

#: Seconds an SSE stream stays open after ``finished`` so late cross-process server spans arrive.
#:
#: The server trace emitter batches spans with a 0.5 s flush interval, so its last batch is posted
#: just after the client finishes. Closing the stream on ``finished`` would hide every server LLM
#: and tool span of a fresh run, so the handler forwards those frames during a short grace window.
FINISHED_GRACE_SECONDS: Final[float] = 2.0


def _resolve_default(
    value: str | None,
    allowed: tuple[str, ...],
    fallback: str,
    label: str,
) -> str:
    """Resolve one Web-UI selection default, rejecting an invalid explicit value.

    Raises:
        ValueError: when an explicit default is not one of ``allowed``.
    """
    if value is None:
        return fallback
    if value not in allowed:
        raise ValueError(f"Unsupported default {label}: {value}; expected one of {allowed}")
    return value


async def _persisted_trace(
    run_id: str,
    *,
    client_db_path: str | None,
) -> dict[str, object] | None:
    """Rebuild a trace document from the persisted run/transcript of a previous process.

    The client store keeps no separate trace file, but the transcript JSON persists every trace
    span as a timeline entry. The reconstruction is best effort: a run record without a readable
    transcript still returns an (empty) trace document rather than pretending it is unavailable.
    """
    if client_db_path is None:
        return None
    detail = await asyncio.to_thread(read_client_run_detail, client_db_path, run_id)
    if detail is None:
        return None
    transcript: dict[str, object] | None = None
    spans: list[dict[str, object]] = []
    transcript_path = detail.get("transcriptJson")
    if isinstance(transcript_path, str) and Path(transcript_path).is_file():
        try:
            text = await asyncio.to_thread(Path(transcript_path).read_text, encoding="utf-8")
            document = json.loads(text)
        except (OSError, ValueError):
            document = None
        if isinstance(document, dict):
            transcript = document
            events = document.get("events")
            if isinstance(events, list):
                spans = [
                    _span_from_transcript_event(event)
                    for event in events
                    if isinstance(event, dict) and event.get("entryType") == "trace"
                ]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "runId": run_id,
        "scenario": detail.get("scenario"),
        "status": detail.get("status"),
        "spans": sorted(spans, key=_span_seq),
        "transcript": transcript,
        "persisted": True,
    }


async def _run_trace_json(
    request: Request,
    *,
    manager: RunManager,
    client_db_path: str | None,
) -> Response:
    """Return the live trace document, falling back to the persisted transcript."""
    run_id = request.path_params["run_id"]
    run = manager.get(run_id)
    if run is not None:
        spans = sorted(run.spans.values(), key=_span_seq)
        return JSONResponse(
            {
                "schemaVersion": SCHEMA_VERSION,
                "runId": run.run_id,
                "scenario": run.scenario,
                "status": run.status,
                "spans": spans,
                "transcript": run.transcript.to_dict() if run.transcript is not None else None,
            }
        )
    persisted = await _persisted_trace(run_id, client_db_path=client_db_path)
    if persisted is not None:
        return JSONResponse(persisted)
    return JSONResponse(
        {"error": "trace 仅本次进程内可看", "code": "trace_not_available"},
        status_code=404,
    )


async def _ingest_run_trace(request: Request, *, manager: RunManager) -> Response:
    """Ingest the cross-process server spans of one run."""
    run = manager.get(request.path_params["run_id"])
    if run is None:
        # A stale child process posts spans for a run that this UI instance does not own (for
        # example after a UI restart). Keep the reason in ui.log so the operator can tell it
        # apart from a token mismatch.
        _LOGGER.warning("trace ingest rejected: unknown run %s", request.path_params["run_id"])
        return JSONResponse({"error": "Unknown run.", "code": "unknown_run"}, status_code=404)
    if not _trace_token_ok(request):
        _LOGGER.warning("trace ingest rejected: invalid token")
        return JSONResponse(
            {"error": "Invalid trace token.", "code": "trace_token_invalid"},
            status_code=403,
        )
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(
            {"error": "The body must be a JSON span or span list.", "code": "trace_body_invalid"},
            status_code=400,
        )
    spans = _coerce_trace_payload(body)
    if spans is None:
        return JSONResponse(
            {"error": "The body must be a JSON span or span list.", "code": "trace_body_invalid"},
            status_code=400,
        )
    for index, span in enumerate(spans):
        problem = _validate_trace_span(span, run.run_id)
        if problem is not None:
            return JSONResponse(
                {"error": f"span[{index}]: {problem}", "code": "span_invalid"},
                status_code=400,
            )
    created = 0
    for span in spans:
        before = len(run.traces)
        run.record_trace(span)
        if len(run.traces) > before:
            created += 1
    response: dict[str, object] = {"accepted": created, "runId": run.run_id}
    if created < len(spans):
        response["deduplicated"] = len(spans) - created
    return JSONResponse(response, status_code=202)


@dataclass(frozen=True)
class _StartRunDefaults:
    """Process-level defaults and lookups the ``POST /api/runs`` parser needs."""

    scenario: str
    mode: str
    protocol: str
    transport: str
    discovery: str
    intent_mode: str
    protocol_defaults: Mapping[str, Mapping[str, str]]
    scenarios_by_protocol: Mapping[str, tuple[str, ...]]
    scenario_names: tuple[str, ...]
    config: SampleConfig
    client_store: ClientStore | None


@dataclass(frozen=True)
class _StartRunCommand:
    """One validated ``POST /api/runs`` body."""

    scenario: str
    mode: str
    transport: str
    discovery: str
    protocol: str
    intent_mode: str
    user_request: str | None
    conversation_id: str | None
    external_conversation_id: str | None
    trace_id: str | None
    chain_id: str | None
    parent_run_id: str | None
    user_id: str | None
    idempotency_key: str | None
    target_task_id: str | None
    target_context_id: str | None
    target_server_task_id: str | None
    target_server_context_id: str | None
    raw_source: object


def _start_error(message: str, *, code: str | None = None, status_code: int = 400) -> JSONResponse:
    """Build one rejected start-run response."""
    payload: dict[str, object] = {"error": message}
    if code is not None:
        payload["code"] = code
    return JSONResponse(payload, status_code=status_code)


def _parse_start_fields(
    body: object,
    defaults: _StartRunDefaults,
) -> _StartRunCommand | JSONResponse:
    """Parse the typed fields of one start-run body without touching the EMS."""
    if not isinstance(body, dict):
        return _start_error("The request body must be a JSON object.", code="body_not_object")
    scenario = body.get("scenario", defaults.scenario)
    mode = body.get("mode", defaults.mode)
    protocol = body.get("protocol", defaults.protocol)
    protocol_defaults = defaults.protocol_defaults.get(str(protocol), {})
    # The page sends only the protocol; the backend owns each request form's hop so a stale
    # browser value can never send standard A2A through the A2A-T discovery path.
    transport = body.get("transport") or protocol_defaults.get("transport") or defaults.transport
    discovery = body.get("discovery") or protocol_defaults.get("discovery") or defaults.discovery
    intent_mode = body.get("intentMode", defaults.intent_mode)
    raw_user_request = body.get("userRequest")
    if raw_user_request is not None and not isinstance(raw_user_request, str):
        return _start_error("The userRequest field must be a string.")
    user_request = raw_user_request.strip() if isinstance(raw_user_request, str) else None
    optional_strings: dict[str, str | None] = {}
    for field_name in (
        "conversationId",
        "externalConversationId",
        "traceId",
        "chainId",
        "parentRunId",
        "userId",
        "idempotencyKey",
    ):
        raw_value = body.get(field_name)
        if raw_value is not None and not isinstance(raw_value, str):
            return _start_error(f"The {field_name} field must be a string.")
        optional_strings[field_name] = (
            raw_value.strip() if isinstance(raw_value, str) and raw_value.strip() else None
        )
    target_task_id = body.get("targetTaskId")
    target_context_id = body.get("targetContextId")
    target_server_task_id = body.get("targetServerTaskId")
    target_server_context_id = body.get("targetServerContextId")
    for field_name, value in (
        ("targetTaskId", target_task_id),
        ("targetContextId", target_context_id),
        ("targetServerTaskId", target_server_task_id),
        ("targetServerContextId", target_server_context_id),
    ):
        if value is not None and not isinstance(value, str):
            return _start_error(f"The {field_name} field must be a string.")
    resolved_target_task = target_task_id.strip() if isinstance(target_task_id, str) else ""
    resolved_target_context = target_context_id.strip() if isinstance(target_context_id, str) else ""
    resolved_server_task = target_server_task_id.strip() if isinstance(target_server_task_id, str) else ""
    resolved_server_context = (
        target_server_context_id.strip() if isinstance(target_server_context_id, str) else ""
    )
    if bool(resolved_target_task) != bool(resolved_target_context):
        return _start_error(
            "targetTaskId and targetContextId must be provided together.",
            code="target_pair_required",
        )
    if bool(resolved_server_task) != bool(resolved_server_context):
        return _start_error(
            "targetServerTaskId and targetServerContextId must be provided together.",
            code="target_server_pair_required",
        )
    return _StartRunCommand(
        scenario=str(scenario),
        mode=str(mode),
        transport=str(transport),
        discovery=str(discovery),
        protocol=str(protocol),
        intent_mode=str(intent_mode),
        user_request=user_request,
        conversation_id=optional_strings["conversationId"],
        external_conversation_id=optional_strings["externalConversationId"],
        trace_id=optional_strings["traceId"],
        chain_id=optional_strings["chainId"],
        parent_run_id=optional_strings["parentRunId"],
        user_id=optional_strings["userId"],
        idempotency_key=optional_strings["idempotencyKey"],
        target_task_id=resolved_target_task or None,
        target_context_id=resolved_target_context or None,
        target_server_task_id=resolved_server_task or None,
        target_server_context_id=resolved_server_context or None,
        raw_source=body.get("source"),
    )


async def _validate_target_task(
    command: _StartRunCommand,
    defaults: _StartRunDefaults,
) -> JSONResponse | None:
    """Validate a Modify target against the EMS and the pure-A2A run mapping."""
    target_task = command.target_task_id or ""
    target_context = command.target_context_id or ""
    server_task = command.target_server_task_id or ""
    server_context = command.target_server_context_id or ""
    protocol = command.protocol
    discovery = command.discovery
    if not target_task:
        if server_task:
            return _start_error(
                "targetServerTaskId/targetServerContextId require targetTaskId.",
                code="target_pair_required",
            )
        return None
    if protocol not in (PROTOCOL_A2A_T, PROTOCOL_PURE):
        return _start_error(
            "A Modify-only run requires A2A-T or pure A2A.",
            code="target_protocol_unsupported",
        )
    # The picker always reads the vendor EMS from this process, while a pure run's own hop
    # is the OSS Agent (direct). What matters is that the page can validate the vendor
    # Task; an A2A-T run additionally continues that same Task directly.
    if defaults.config.discovery != DISCOVERY_EMS or (
        protocol == PROTOCOL_A2A_T and discovery != DISCOVERY_EMS
    ):
        return _start_error(
            "The task picker is available only with EMS discovery.",
            code="target_discovery_unsupported",
        )
    try:
        task = await read_task(defaults.config, target_task)
    except EmsConfigError as exc:
        return _start_error(str(exc), code="ems_not_configured", status_code=503)
    except EmsError as exc:
        return _start_error(
            f"The target Task could not be read: {exc}",
            code="ems_unavailable",
            status_code=502,
        )
    if task is None:
        return _start_error(
            "The target Task does not exist on the EMS.",
            code="target_missing",
            status_code=409,
        )
    if task.get("state") not in MODIFIABLE_STATES:
        payload = {
            "error": (
                "The target Task is not in a modifiable state (SUBMITTED or WORKING); "
                "refresh the task list and choose another one."
            ),
            "code": "target_not_modifiable",
            "state": task.get("state"),
        }
        return JSONResponse(payload, status_code=409)
    task_context = task.get("contextId")
    if isinstance(task_context, str) and task_context and task_context != target_context:
        return _start_error(
            "The target Task context does not match the EMS Task.",
            code="target_context_mismatch",
            status_code=409,
        )
    if protocol == PROTOCOL_PURE and discovery == DISCOVERY_EMS:
        # A direct standard-A2A Modify addresses the vendor Task itself: targetTaskId is
        # the wire taskId, and there is no outer Task to name.
        if server_task:
            return _start_error(
                "A direct standard-A2A Modify addresses the vendor Task; drop "
                "targetServerTaskId/targetServerContextId.",
                code="target_server_not_used",
            )
        return None
    if protocol == PROTOCOL_PURE:
        # The vendor Task is only the picker's identity. The message must continue the
        # A2A peer's outer Task, and only a pure run that observed this vendor Task knows
        # that id. Refuse rather than send a message the peer would treat as a new Task.
        if not server_task:
            return _start_error(
                "A pure-A2A Modify needs the A2A peer's Task and context "
                "(targetServerTaskId/targetServerContextId).",
                code="target_server_pair_required",
            )
        mapping = await _pure_run_mapping(defaults.client_store)
        if mapping.get(target_task) != (server_task, server_context):
            return _start_error(
                "No pure-A2A run of this page owns the target Task; create the "
                "Task from this page first or use the A2A-T request form.",
                code="target_server_mapping_missing",
                status_code=409,
            )
    return None


def _validate_run_choices(
    command: _StartRunCommand,
    defaults: _StartRunDefaults,
) -> JSONResponse | None:
    """Reject a scenario/mode/protocol/transport/discovery/intent combination."""
    requested_scenarios = defaults.scenarios_by_protocol.get(
        command.protocol,
        (
            PURE_PROTOCOL_SCENARIOS
            if command.protocol == PROTOCOL_PURE
            else defaults.scenario_names
        ),
    )
    if (
        command.target_task_id
        and command.protocol == PROTOCOL_PURE
        and command.scenario in defaults.scenario_names
    ):
        # A pure Modify carries the operator's text; the scenario only labels the run and
        # supplies the Modify example. It is not a request form the pure list curates.
        requested_scenarios = (command.scenario,)
    if command.scenario not in requested_scenarios:
        return _start_error(
            f"Unsupported scenario for protocol {command.protocol}: {command.scenario}; "
            f"expected one of {requested_scenarios}"
        )
    if command.mode not in UI_MODES:
        return _start_error(f"Unsupported mode: {command.mode}; expected one of {UI_MODES}")
    if command.protocol not in SUPPORTED_PROTOCOLS:
        return _start_error(
            f"Unsupported protocol: {command.protocol}; expected one of {SUPPORTED_PROTOCOLS}"
        )
    if command.transport not in SUPPORTED_TRANSPORTS:
        return _start_error(
            f"Unsupported transport: {command.transport}; expected one of {SUPPORTED_TRANSPORTS}"
        )
    if command.discovery not in SUPPORTED_DISCOVERY_MODES:
        return _start_error(
            f"Unsupported discovery: {command.discovery}; expected one of {SUPPORTED_DISCOVERY_MODES}"
        )
    if command.intent_mode not in SUPPORTED_INTENT_MODES:
        return _start_error(
            f"Unsupported intent mode: {command.intent_mode}; expected one of {SUPPORTED_INTENT_MODES}"
        )
    return None


async def _parse_start_run(
    body: object,
    defaults: _StartRunDefaults,
) -> _StartRunCommand | JSONResponse:
    """Parse and validate one start-run body.

    The handler only schedules the run; everything a bad request can reject is decided here,
    including the target-Task checks against the EMS and the pure-A2A mapping.
    """
    parsed = _parse_start_fields(body, defaults)
    if isinstance(parsed, JSONResponse):
        return parsed
    error = await _validate_target_task(parsed, defaults)
    if error is not None:
        return error
    error = _validate_run_choices(parsed, defaults)
    if error is not None:
        return error
    return parsed


def create_app(
    config: SampleConfig,
    *,
    runs_dir: Path | None = None,
    runtime_factory: RuntimeFactory | None = None,
    catalog: RunCatalog | None = None,
    env_path: Path | None = None,
    client_store: ClientStore | None = None,
    memory_turns: int = 6,
    default_scenario: str | None = None,
    default_mode: str | None = None,
    default_transport: str | None = None,
    default_discovery: str | None = None,
    finished_grace_seconds: float = FINISHED_GRACE_SECONDS,
    metrics_grace_seconds: float = 0.0,
    bind_host: str = "127.0.0.1",
    default_brand: str = BRAND_ORANGE,
    server_url: str | None = None,
    allow_insecure_bind: bool = False,
    intent_review: bool | None = None,
    protocol: str = PROTOCOL_A2A_T,
    protocols: tuple[str, ...] | None = None,
    ems_enabled: bool | None = None,
    tester_prompt_client: Any | None = None,
) -> Starlette:
    """Build the Starlette application of the Web UI.

    Args:
        config: process-level sample configuration (language and model mode are read-only).
        runs_dir: transcript directory; defaults to the sample ``runs/`` directory.
        runtime_factory: optional runtime builder (tests inject a deterministic double).
        catalog: run catalog of the deployment; defaults to the demo scenarios.
        env_path: source ``.env`` handed to the real client runtime.
        client_store: optional client persistence store (conversations, runs, negotiations).
        memory_turns: number of recent turns injected into the next run's prompts.
        default_scenario: scenario preselected by the page and used when a start body omits it;
            defaults to the first supported scenario.
        default_mode: decision mode preselected/used by default; defaults to ``auto``.
        default_transport: transport preselected/used by default; defaults to the process-level
            ``A2AT_SAMPLE_TRANSPORT`` value.
        default_discovery: discovery preselected/used by default; defaults to the process-level
            ``A2AT_SAMPLE_DISCOVERY`` value.
        finished_grace_seconds: seconds an event stream stays open after ``finished`` to forward
            the server spans that a cross-process run posts just after completion; ``0`` closes
            immediately (tests that do not exercise the race).
        metrics_grace_seconds: seconds a finished run waits before its per-run metrics are
            persisted, so the last batched server spans are included; ``0`` persists immediately
            (tests and callers that query live metrics only).
        bind_host: address the caller will bind; a non-loopback bind needs an auth token.
        default_brand: presentation color theme (``orange`` or ``huawei``); the page can switch it
            at runtime and remembers the choice in local storage.
        server_url: base URL of the A2A server.
        allow_insecure_bind: explicit opt-in for a trusted-LAN bind without ``A2AT_SAMPLE_AUTH_TOKEN``;
            only the Web UI exposes this, never the A2A server.
        intent_review: whether confirm mode waits for approval 1; defaults to true.
        protocol: default interaction protocol of this UI process.
        protocols: interaction protocols the page may switch between; defaults to ``(protocol,)``.
            ``("a2a-t", "pure")`` exposes both request forms of the same agent.
        ems_enabled: whether the deployment talks to the vendor EMS; when ``None``, the process
            discovery mode decides. It selects each protocol's default hop (A2A-T and standard
            A2A both direct to the EMS on a vendor deployment, otherwise to the local RAN Agent).
        tester_prompt_client: optional SDK prompt client injected into the tester's SDK stages
            (tests use a fake; production builds the real client lazily).

    Returns:
        The assembled Starlette application.

    Raises:
        ValueError: when an explicit default is not a supported value.
    """
    if default_brand not in SUPPORTED_BRANDS:
        raise ValueError(f"Unsupported presentation brand: {default_brand}; expected one of {SUPPORTED_BRANDS}")
    index_html = (PRESENTATION_DIR / "index.html").read_text(encoding="utf-8")
    index_html = index_html.replace("__A2AT_DEFAULT_BRAND__", default_brand)
    # The page ships the Chinese template; let it hide that copy before the first paint when
    # the process language is different. The client applies the real copy after /api/meta.
    index_html = index_html.replace("__A2AT_LANGUAGE__", config.language)
    validate_bind_security(bind_host, config.auth_token, allow_insecure=allow_insecure_bind)
    if catalog is None:
        from ossagent.business.catalog import DemoRunCatalog

        catalog = DemoRunCatalog.from_config(config)
    resolved_catalog: RunCatalog = catalog
    scenario_names = resolved_catalog.names
    advertised_protocols = tuple(
        candidate for candidate in (protocols or (protocol,)) if candidate in DEMO_PROTOCOLS
    ) or (PROTOCOL_A2A_T,)
    resolved_protocol = protocol if protocol in advertised_protocols else advertised_protocols[0]

    def _scenarios_for(candidate: str) -> tuple[str, ...]:
        """Return the scenarios the page may offer for one advertised protocol."""
        if candidate == PROTOCOL_PURE:
            names = PURE_PROTOCOL_SCENARIOS
        else:
            names = scenario_names
        return tuple(name for name in names if name in scenario_names)

    scenarios_by_protocol = {candidate: _scenarios_for(candidate) for candidate in advertised_protocols}
    active_scenarios = tuple(
        name for name in scenario_names if any(name in names for names in scenarios_by_protocol.values())
    )
    if not active_scenarios:
        active_scenarios = tuple(scenario_names)
    resolved_default_scenario = _resolve_default(default_scenario, active_scenarios, active_scenarios[0], "scenario")
    resolved_default_mode = _resolve_default(default_mode, UI_MODES, MODE_AUTO, "mode")
    config_transport = config.transport if config.transport in SUPPORTED_TRANSPORTS else SUPPORTED_TRANSPORTS[0]
    resolved_default_transport = _resolve_default(
        default_transport, SUPPORTED_TRANSPORTS, config_transport, "transport"
    )
    config_discovery = (
        config.discovery if config.discovery in SUPPORTED_DISCOVERY_MODES else SUPPORTED_DISCOVERY_MODES[0]
    )
    resolved_default_discovery = _resolve_default(
        default_discovery, SUPPORTED_DISCOVERY_MODES, config_discovery, "discovery"
    )
    # One agent serves both request forms, but the deployment decides the hop: A2A-T calls the
    # vendor EMS directly (or discovers the local RAN Agent), while standard A2A does the same.
    # The hop is deployment-level and validated at startup.
    resolved_ems = (config.discovery == DISCOVERY_EMS) if ems_enabled is None else ems_enabled
    pure_hop_ems = config.pure_hop == PURE_HOP_EMS
    if pure_hop_ems and not resolved_ems:
        raise ValueError(
            "A2AT_SAMPLE_PURE_HOP=ems requires the ems discovery; a direct standard-A2A client "
            "has no vendor endpoint to discover"
        )
    protocol_defaults: dict[str, dict[str, str]] = {
        PROTOCOL_A2A_T: {
            "discovery": DISCOVERY_EMS if resolved_ems else DISCOVERY_DIRECT,
            # The launcher pins the EMS transport: a real vendor run uses webhook.
            "transport": resolved_default_transport,
        },
        PROTOCOL_PURE: {
            "discovery": DISCOVERY_EMS if pure_hop_ems else DISCOVERY_DIRECT,
            # The direct hop talks to the vendor with the deployment transport (webhook on the
            # real EMS); the local hop keeps its historical SSE form.
            "transport": resolved_default_transport if pure_hop_ems else TRANSPORT_SSE,
        },
    }
    resolved_intent_mode = (
        config.intent_mode if config.intent_mode in SUPPORTED_INTENT_MODES else SUPPORTED_INTENT_MODES[0]
    )
    start_defaults = _StartRunDefaults(
        scenario=resolved_default_scenario,
        mode=resolved_default_mode,
        protocol=resolved_protocol,
        transport=resolved_default_transport,
        discovery=resolved_default_discovery,
        intent_mode=resolved_intent_mode,
        protocol_defaults=protocol_defaults,
        scenarios_by_protocol=scenarios_by_protocol,
        scenario_names=scenario_names,
        config=config,
        client_store=client_store,
    )
    resolved_intent_review = True if intent_review is None else intent_review
    # One decision session service per UI process: construction opens SQLite and the first
    # operation runs the schema script, so paying it per run was pure duplication.
    from ossagent.decision.provider import DecisionSessions

    decision_sessions = DecisionSessions(config.client_db_path)

    async def default_factory(
        resolved_config: SampleConfig,
        scenario: str,
        mode: str,
        transport: str,
        discovery: str,
        *,
        protocol: str = PROTOCOL_A2A_T,
        run_id: str = "",
        prepared_task_t: str | None = None,
        prepared_filled: Mapping[str, object] | None = None,
        pure_reply_source: str = "",
    ) -> ClientRuntimeLike:
        """Build the real client runtime with the app's source ``.env``."""
        from ossagent.composition import build_ossagent_runtime

        return await build_ossagent_runtime(
            resolved_config,
            scenario,
            mode,
            transport,
            discovery,
            protocol=protocol,
            run_id=run_id,
            env_path=env_path,
            prepared_task_t=prepared_task_t,
            prepared_filled=prepared_filled,
            pure_reply_source=pure_reply_source,
            decision_sessions=decision_sessions,
        )

    resolved_runs_dir = runs_dir or Path(config.runs_dir)
    manager = RunManager(
        config=config,
        runtime_factory=runtime_factory or default_factory,
        catalog=resolved_catalog,
        runs_dir=resolved_runs_dir,
        store=client_store,
        memory_turns=memory_turns,
        intent_review=resolved_intent_review,
        metrics_grace_seconds=metrics_grace_seconds,
    )
    # Install the run-id router before any run is built. Uvicorn also runs the lifespan, but the
    # ASGI test client may not, and an in-process server already emits on its own thread.
    set_global_sink(manager.route_external_span)
    # One catalog instance is shared by the tester console. The process language resolves each
    # case's bilingual ``name`` once, at snapshot build time.
    case_catalog = CaseCatalog(language=config.language)
    # The tester report fetches Langfuse traces with the same credentials the client uses. The
    # sample's `.env` is above the runs directory, so passing the loaded config avoids making it
    # rediscover them (``langfuse_export`` only reads the cwd).
    trace_config: LangfuseConfig | None = None
    if config.langfuse_public_key and config.langfuse_secret_key:
        try:
            trace_config = load_langfuse_config(
                host=config.langfuse_base_url,
                public_key=config.langfuse_public_key,
                secret_key=config.langfuse_secret_key,
            )
        except LangfuseConfigError as exc:
            _LOGGER.warning("Langfuse trace fetch disabled: %s", exc)
            trace_config = None
    tester_routes, tester_batches = build_tester_routes(
        runs=manager,
        protocols=advertised_protocols,
        scenarios_by_protocol=scenarios_by_protocol,
        protocol_defaults=protocol_defaults,
        server_url=server_url,
        server_auth_token=config.server_auth_token,
        runs_dir=resolved_runs_dir,
        client_db_path=config.client_db_path,
        ems_enabled=resolved_ems,
        language=config.language,
        model_mode=config.model_mode,
        model_label=config.model_label,
        metrics_grace_seconds=metrics_grace_seconds,
        prompt_client=tester_prompt_client,
        catalog=case_catalog,
        # The SDK stages must read the same .env the run runtime reads; otherwise the preflight
        # and the run can resolve different models and disagree on the same request.
        env_path=env_path,
        pure_hop=config.pure_hop,
        trace_config=trace_config,
    )
    # The status page is process-wide: it must see every browser's batches, so it reads the same
    # tester manager the owner-filtered console uses.
    status_routes = build_status_routes(batches=tester_batches)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None, None]:
        del app
        _LOGGER.info(
            "web ui starting: language=%s model_mode=%s client_db=%s",
            config.language,
            config.model_mode,
            config.client_db_path or "memory",
        )
        # A run whose remote Task is still executing survives the restart; only runs without one
        # are marked interrupted. This must be the first store operation of the process.
        recovered = await manager.recover_runs()
        if recovered:
            _LOGGER.info("recovered %d long-running run(s)", recovered)
        # Apply the decision-session retention window before the first run of this process.
        await manager.sweep_sessions()
        if config.discovery == DISCOVERY_EMS and config.transport == TRANSPORT_WEBHOOK:
            # Bind the process-level callback receiver now. A public URL pins the port, so a
            # collision can only fail; discovering it here reports it at startup instead of after
            # the operator has already approved a run. Later runs reuse this same instance.
            from shared.webhook import get_shared_webhook

            shared_webhook = await get_shared_webhook(config)
            _LOGGER.info("webhook receiver ready: push_url=%s", shared_webhook.url)
        # Producers that emit from another thread/task (e.g. an in-process server) cannot see a
        # run-local sink; route their spans by the run id they carry.
        set_global_sink(manager.route_external_span)
        try:
            yield
        finally:
            set_global_sink(None)
            await tester_batches.shutdown()
            await manager.shutdown()
            # The callback receiver is process-owned, not run-owned; release its port on shutdown.
            from shared.webhook import close_shared_webhooks

            await close_shared_webhooks()
            _LOGGER.info("web ui stopped")

    async def index(request: Request) -> Response:
        del request
        return HTMLResponse(index_html)

    async def meta(request: Request) -> Response:
        del request
        return JSONResponse(
            {
                "language": config.language,
                "modelMode": config.model_mode,
                "modelLabel": config.model_label,
                "scenarios": list(active_scenarios),
                "scenarioRequests": {
                    name: _scenario_request(resolved_catalog, name, config.language) for name in active_scenarios
                },
                # The presentation can list running Tasks only when the client talks to the real
                # EMS; a direct local server has no vendor task list endpoint.
                "emsTasksEnabled": config.discovery == DISCOVERY_EMS,
                "modifyRequest": _modify_request(config, config.language),
                "modes": list(UI_MODES),
                "protocol": resolved_protocol,
                "protocols": list(advertised_protocols),
                "scenariosByProtocol": {name: list(names) for name, names in scenarios_by_protocol.items()},
                "protocolDefaults": protocol_defaults,
                "pureScenarios": list(PURE_PROTOCOL_SCENARIOS),
                "defaultProtocol": resolved_protocol,
                "transports": list(SUPPORTED_TRANSPORTS),
                "discoveries": list(SUPPORTED_DISCOVERY_MODES),
                "defaultScenario": resolved_default_scenario,
                "defaultMode": resolved_default_mode,
                "defaultTransport": resolved_default_transport,
                "defaultDiscovery": resolved_default_discovery,
                "defaultIntentMode": resolved_intent_mode,
                "intentModes": list(SUPPORTED_INTENT_MODES),
                "defaultBrand": default_brand,
                "brands": list(SUPPORTED_BRANDS),
                "decisionMode": resolved_default_mode,
                "intentReview": resolved_intent_review and resolved_default_mode == "confirm",
                "metricsEnabled": config.client_db_path is not None,
                # The UI must keep its stream open at least as long as the backend grace window,
                # otherwise the server's last trace batch is posted to a closed subscriber.
                "finishedGraceMs": int(round(finished_grace_seconds * 1000)),
            }
        )

    async def start_run(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            return _start_error("The request body must be a JSON object.", code="body_not_object")
        parsed = await _parse_start_run(body, start_defaults)
        if isinstance(parsed, JSONResponse):
            return parsed
        try:
            run = await manager.start(
                parsed.scenario,
                parsed.mode,
                parsed.transport,
                parsed.discovery,
                parsed.user_request,
                protocol=parsed.protocol,
                conversation_id=parsed.conversation_id,
                external_conversation_id=parsed.external_conversation_id,
                trace_id=parsed.trace_id,
                chain_id=parsed.chain_id,
                parent_run_id=parsed.parent_run_id,
                user_id=parsed.user_id or "web-user",
                idempotency_key=parsed.idempotency_key,
                intent_mode=parsed.intent_mode,
                source=request_source(request, parsed.raw_source),
                target_task_id=parsed.target_task_id,
                target_context_id=parsed.target_context_id,
                target_server_task_id=parsed.target_server_task_id,
                target_server_context_id=parsed.target_server_context_id,
            )
        except RunConflictError as exc:
            return JSONResponse({"error": str(exc), "code": "run_conflict"}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "invalid_run"}, status_code=400)
        reused = run.task is None
        return JSONResponse(
            {
                "runId": run.run_id,
                "conversationId": run.conversation_id,
                "traceId": run.trace_id,
                "chainId": run.chain_id,
                "parentRunId": run.parent_run_id or None,
                "deduplicated": reused,
                "protocol": run.protocol,
                "language": config.language,
                "modelMode": config.model_mode,
                "modelLabel": config.model_label,
                "discovery": parsed.discovery,
                "intentMode": run.intent_mode or parsed.intent_mode,
            },
            status_code=200 if reused else 202,
        )

    async def run_trace_json(request: Request) -> Response:
        return await _run_trace_json(
            request, manager=manager, client_db_path=config.client_db_path
        )

    async def ingest_trace(request: Request) -> Response:
        return await _ingest_run_trace(request, manager=manager)

    ems_task_routes = build_ems_task_routes(
        config=config, manager=manager, client_store=client_store
    )
    run_routes = build_run_routes(
        manager=manager,
        runs_dir=resolved_runs_dir,
        finished_grace_seconds=finished_grace_seconds,
    )
    app = Starlette(
        routes=[
            Route("/", index),
            Route("/api/meta", meta),
            *ems_task_routes,
            Route("/api/runs", start_run, methods=["POST"]),
            *run_routes,
            Route("/api/runs/{run_id}/trace", ingest_trace, methods=["POST"]),
            Route("/api/runs/{run_id}/trace.json", run_trace_json),
            *tester_routes,
            *status_routes,
            Mount("/static", app=StaticFiles(directory=PRESENTATION_DIR), name="static"),
        ],
        lifespan=lifespan,
        middleware=(
            [
                Middleware(
                    BearerAuthMiddleware,
                    token=config.auth_token,
                    protected_prefixes=("/api/", "/metrics"),
                    # The trace ingest route carries the run-scoped local trace token instead of
                    # the user bearer; the handler still rejects a wrong or absent trace token.
                    public_path_patterns=(TRACE_INGEST_PATH_PATTERN,),
                    # The page copies ``?token=…`` into this cookie, so fetch and EventSource
                    # (which cannot set an Authorization header) carry the same token.
                    cookie_name=UI_TOKEN_COOKIE,
                )
            ]
            if config.auth_token
            else []
        )
        + [
            # An external caller that starts a run with a W3C ``traceparent`` makes that context
            # current, so ``create_langfuse_exporter`` joins the caller's trace instead of opening
            # an unrelated one. Browser requests carry no traceparent and are unaffected.
            Middleware(TracePropagationMiddleware)
        ],
    )
    install_health_routes(
        app,
        service="ran-energy-saving-web",
        checks={"client_store": lambda: sqlite_ready(config.client_db_path)},
    )
    install_metrics_route(app)
    app.state.run_manager = manager
    app.state.client_store = client_store
    app.state.config = config
    app.state.tester_batches = tester_batches
    return app


def _now_iso() -> str:
    """Return the current UTC time in ISO 8601 form (UI timestamps)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _modify_request(config: SampleConfig, language: str) -> str:
    """Return the Modify request shown for a selected running Task, vendor-profiled."""
    from ossagent.business.catalog import profile_request_text

    region = config.ems_region if config.discovery == DISCOVERY_EMS else ""
    return profile_request_text(
        resolve_modify_request(language),
        language=language,
        region=region,
    )


def _scenario_request(catalog: RunCatalog, name: str, language: str) -> str:
    """Return the request shown for one scenario.

    The catalog carries the vendor profile, so the page pre-fills exactly the text the client will
    send. The page never shows a neutral name that the wire later replaces.
    """
    try:
        return catalog.spec(name, language=language).user_request
    except KeyError:
        return resolve_example_request(name, language)


def _span_seq(span: Mapping[str, object]) -> int:
    """Return the ``seq`` of one span, ``0`` when absent."""
    value = span.get("seq")
    return value if isinstance(value, int) else 0


def _span_from_transcript_event(event: Mapping[str, object]) -> dict[str, object]:
    """Map one persisted transcript trace row back to the ``trace.json`` span shape."""
    return {
        "spanId": event.get("spanId"),
        "parentSpanId": event.get("parentSpanId"),
        "seq": event.get("seq"),
        "phase": event.get("phase"),
        "phaseStep": event.get("phaseStep"),
        "kind": event.get("kind"),
        "title": event.get("summary"),
        "actor": event.get("actor") or "server",
        "side": event.get("side") or "server",
        "direction": event.get("direction"),
        "status": event.get("status"),
        "round": event.get("round"),
        "contextId": event.get("contextId"),
        "taskId": event.get("taskId"),
        "detail": event.get("detail"),
        "startedAt": event.get("ts"),
        "durationMs": event.get("durationMs"),
    }


def _trace_token_ok(request: Request) -> bool:
    """Check the local trace token (``A2AT_SAMPLE_TRACE_TOKEN``), failing closed.

    The server process only posts server spans when ``run_demo.py --ui`` configured the same token
    for both processes (design §4/§7). Without a configured token the ingestion route is disabled
    instead of open, so a stray process cannot inject rows into a run timeline.
    """
    expected = os.environ.get("A2AT_SAMPLE_TRACE_TOKEN", "").strip()
    if not expected:
        return False
    supplied = request.headers.get("x-a2at-trace-token", "").strip()
    if supplied == expected:
        return True
    authorization = request.headers.get("authorization", "")
    return authorization == f"Bearer {expected}"


def _coerce_trace_payload(body: object) -> list[dict[str, object]] | None:
    """Return the spans of one JSON list/dict body, ``None`` when malformed."""
    if isinstance(body, list):
        if not all(isinstance(item, Mapping) for item in body):
            return None
        return [dict(item) for item in body if isinstance(item, Mapping)]
    if isinstance(body, Mapping):
        nested = body.get("spans")
        if isinstance(nested, list):
            return _coerce_trace_payload(nested)
        return [dict(body)]
    return None


def _validate_trace_span(span: Mapping[str, object], run_id: str) -> str | None:
    """Validate one ingested server span; return a readable problem, ``None`` when valid.

    The UI is the single owner of the ordering and of the phase vocabulary, so it rejects a
    malformed envelope early: an unknown phase or schema version, a non-string kind/title, a
    ``detail`` that is not an object, or a ``runId`` pointing at another run.
    """
    schema_version = span.get("schemaVersion")
    if schema_version is not None and schema_version != SCHEMA_VERSION:
        return f"unsupported schemaVersion {schema_version!r}"
    span_run_id = span.get("runId")
    if span_run_id not in (None, "") and span_run_id != run_id:
        return f"runId {span_run_id!r} does not match the run"
    phase = span.get("phase")
    # ``task_modify`` is an optional two-phase phase; it is not part of every run's phase set but
    # is a valid span phase once a Modify continuation starts.
    allowed_phases = (*PHASES, PHASE_TASK_MODIFY)
    if not isinstance(phase, str) or phase not in allowed_phases:
        return f"unknown phase {phase!r}; expected one of {allowed_phases}"
    kind = span.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        return "kind must be a non-empty string"
    for field_name in ("spanId", "title", "stage", "actor", "side", "status"):
        value = span.get(field_name)
        if value is not None and not isinstance(value, str):
            return f"{field_name} must be a string"
    detail = span.get("detail")
    if detail is not None and not isinstance(detail, Mapping):
        return "detail must be an object"
    duration = span.get("durationMs")
    if duration is not None and not isinstance(duration, (int, float)):
        return "durationMs must be a number"
    return None


__all__ = [
    "RunConflictError",
    "RunManager",
    "RunState",
    "create_app",
]
