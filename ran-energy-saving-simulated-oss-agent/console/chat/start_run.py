"""Start-run request parsing and presentation defaults.

The presentation page posts one JSON body to ``POST /api/runs``. This module owns the body schema,
the process-level defaults it falls back to, and the error envelopes the page renders. The runtime
never sees the HTTP shape.
"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping

from ossagent.a2a.a2a_client.client import EmsConfigError, EmsError
from ossagent.run.spec import RunCatalog
from ossagent.run import UI_MODES
from ossagent.store.ports import ClientStore
from ossagent.scenarios.scenario import (
    PURE_PROTOCOL_SCENARIOS,
    resolve_example_request,
    resolve_modify_request,
)
from infra.config import (
    DISCOVERY_EMS,
    SUPPORTED_DISCOVERY_MODES,
    SUPPORTED_INTENT_MODES,
    SUPPORTED_TRANSPORTS,
    SampleConfig,
)
from data_model.run_constants import (
    PROTOCOL_A2A_T,
    PROTOCOL_PURE,
    SUPPORTED_PROTOCOLS,
)
from starlette.responses import JSONResponse

from console.chat.ems_tasks import MODIFIABLE_STATES, _pure_run_mapping, read_task


def resolve_default(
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



@dataclass(frozen=True)
class StartRunDefaults:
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
    defaults: StartRunDefaults,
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
    defaults: StartRunDefaults,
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
    defaults: StartRunDefaults,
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


async def parse_start_run(
    body: object,
    defaults: StartRunDefaults,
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



def modify_request(config: SampleConfig, language: str) -> str:
    """Return the Modify request shown for a selected running Task, vendor-profiled."""
    from ossagent.scenarios.catalog import profile_request_text

    region = config.ems_region if config.discovery == DISCOVERY_EMS else ""
    return profile_request_text(
        resolve_modify_request(language),
        language=language,
        region=region,
    )


def scenario_request(catalog: RunCatalog, name: str, language: str) -> str:
    """Return the request shown for one scenario.

    The catalog carries the vendor profile, so the page pre-fills exactly the text the client will
    send. The page never shows a neutral name that the wire later replaces.
    """
    try:
        return catalog.spec(name, language=language).user_request
    except KeyError:
        return resolve_example_request(name, language)
