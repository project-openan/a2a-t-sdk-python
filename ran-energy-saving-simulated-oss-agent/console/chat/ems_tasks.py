"""Read and cancel vendor EMS Tasks for the presentation's Running-tasks picker.

Two state sets matter. A2A refuses to append a message to a terminal Task, so a Modify can
continue only ``SUBMITTED`` (accepted, not started yet) and ``WORKING``. A Task waiting for input
(``INPUT_REQUIRED``) cannot be modified by this sample but still holds EMS quota, so the picker can
also list and cancel it. The mapping is deliberately tolerant: vendor revisions expose the same
Task envelope but may fill different optional fields.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Final

from ossagent.a2a.a2a_client.client import EmsClient, EmsConfig, EmsConfigError, EmsError, EmsProtocolError
from ossagent.run import RunManager
from ossagent.store.ports import ClientStore
from infra.config import DISCOVERY_EMS, SampleConfig
from data_model.run_constants import PROTOCOL_PURE
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

_LOGGER = logging.getLogger("ran_energy_saving.ems_tasks")

#: Non-terminal states a Modify can continue (the vendor spelling).
EMS_WORKING_STATE: Final[str] = "TASK_STATE_WORKING"
EMS_SUBMITTED_STATE: Final[str] = "TASK_STATE_SUBMITTED"
#: A Task waiting for input is not modifiable by this sample but still holds EMS quota.
EMS_INPUT_REQUIRED_STATE: Final[str] = "TASK_STATE_INPUT_REQUIRED"
MODIFIABLE_STATES: Final[frozenset[str]] = frozenset({EMS_SUBMITTED_STATE, EMS_WORKING_STATE})
#: States that keep a Task alive on the EMS; all of them can be cancelled.
ACTIVE_STATES: Final[frozenset[str]] = MODIFIABLE_STATES | {EMS_INPUT_REQUIRED_STATE}

_EXCERPT_LENGTH: Final[int] = 180
_REGION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:区域为|区域\s*[:：]|The area is)\s*([^。.\n;；]+)",
    re.IGNORECASE,
)
_SITE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:站点列表[^[]*\[|Site list[^[]*\[)([^\]]+)\]",
    re.IGNORECASE,
)
_TARGET_RE: Final[re.Pattern[str]] = re.compile(r"\{[^}]+\}")


async def list_modifiable_tasks(config: SampleConfig) -> list[dict[str, object]]:
    """Return the EMS Tasks a Modify can continue, newest first.

    Raises:
        ossagent.a2a.a2a_client.client.EmsError: when the EMS is unreachable or rejects the request.
        ossagent.a2a.a2a_client.client.EmsConfigError: when the EMS settings are incomplete.
    """
    return await _list_tasks(config, MODIFIABLE_STATES)


async def list_active_tasks(config: SampleConfig) -> list[dict[str, object]]:
    """Return every EMS Task that still holds quota, newest first.

    ``INPUT_REQUIRED`` Tasks are listed so the operator can cancel them; the picker keeps
    Modify disabled for those rows.

    Raises:
        ossagent.a2a.a2a_client.client.EmsError: when the EMS is unreachable or rejects the request.
        ossagent.a2a.a2a_client.client.EmsConfigError: when the EMS settings are incomplete.
    """
    return await _list_tasks(config, ACTIVE_STATES)


async def _list_tasks(config: SampleConfig, states: frozenset[str]) -> list[dict[str, object]]:
    """Return the EMS Tasks whose state is in ``states``, newest first."""
    client = EmsClient(EmsConfig.from_config(config))
    try:
        document = await client.list_tasks()
    finally:
        await client.aclose()
    tasks = document.get("tasks")
    if not isinstance(tasks, list):
        return []
    rows: list[dict[str, object]] = []
    for task in tasks:
        row = _task_row(task)
        if row is not None and row["state"] in states:
            rows.append(row)
    return rows


async def cancel_ems_task(config: SampleConfig, task_id: str) -> bool:
    """Cancel one EMS Task.

    Returns:
        ``True`` when the EMS accepted the cancellation, ``False`` when it answered the known
        HTTP 503 (cancellation unsupported).

    Raises:
        ossagent.a2a.a2a_client.client.EmsError: when the EMS is unreachable or rejects the request.
        ossagent.a2a.a2a_client.client.EmsConfigError: when the EMS settings are incomplete.
    """
    client = EmsClient(EmsConfig.from_config(config))
    try:
        return await client.cancel_task(task_id)
    finally:
        await client.aclose()


async def read_task(config: SampleConfig, task_id: str) -> dict[str, object] | None:
    """Return one EMS Task row, or ``None`` when the EMS does not know it."""
    client = EmsClient(EmsConfig.from_config(config))
    try:
        try:
            task = await client.get_task(task_id)
        except EmsProtocolError as exc:
            # A Task that disappeared between the list and the send is simply missing; every
            # other EMS failure stays an error the caller must show.
            if "HTTP 404" in str(exc):
                return None
            raise
    finally:
        await client.aclose()
    return _task_row(task)


def _task_row(task: object) -> dict[str, object] | None:
    """Map one Task document to the compact row the picker shows."""
    if not isinstance(task, Mapping):
        return None
    task_id = _first_string(task, "id", "taskId", "task_id")
    if not task_id:
        return None
    task_t = _last_task_t(task)
    text = task_t or _task_text(task)
    return {
        "taskId": task_id,
        "contextId": _first_string(task, "contextId", "context_id"),
        "state": _state(task),
        "summary": _excerpt(_task_text(task)),
        "region": _match(_REGION_RE, text),
        "sites": _sites(text),
        "target": _excerpt(" ".join(_TARGET_RE.findall(text))),
    }


def _state(task: Mapping[str, object]) -> str:
    status = task.get("status")
    if not isinstance(status, Mapping):
        return ""
    state = status.get("state")
    return state.strip() if isinstance(state, str) else ""


def _task_text(task: Mapping[str, object]) -> str:
    """Return the newest human-readable message of the Task."""
    status = task.get("status")
    if isinstance(status, Mapping):
        message = _message_text(status.get("message"))
        if message:
            return message
    history = task.get("history")
    if isinstance(history, list):
        for entry in reversed(history):
            message = _message_text(entry)
            if message:
                return message
    return ""


def _message_text(message: object) -> str:
    if not isinstance(message, Mapping):
        return ""
    parts = message.get("parts")
    if not isinstance(parts, list):
        return ""
    texts = [
        part["text"].strip()
        for part in parts
        if isinstance(part, Mapping) and isinstance(part.get("text"), str) and part["text"].strip()
    ]
    return " ".join(texts)


def _last_task_t(task: Mapping[str, object]) -> str:
    """Return the newest Task-T payload carried by the Task history, or ``""``."""
    history = task.get("history")
    if not isinstance(history, list):
        return ""
    for entry in reversed(history):
        if not isinstance(entry, Mapping):
            continue
        metadata = entry.get("metadata")
        if not isinstance(metadata, Mapping):
            continue
        for key, value in metadata.items():
            if isinstance(key, str) and "Task-T" in key and isinstance(value, str) and value.strip():
                return value
    return ""


def _first_string(document: Mapping[str, object], *keys: str) -> str:
    for key in keys:
        value = document.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _match(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    if match is None:
        return ""
    return match.group(1).strip()


def _sites(text: str) -> list[str]:
    match = _SITE_RE.search(text)
    if match is None:
        return []
    return [item.strip().strip('"“”') for item in re.split(r"[,，、]", match.group(1)) if item.strip()]


def _excerpt(text: str) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= _EXCERPT_LENGTH:
        return collapsed
    return f"{collapsed[:_EXCERPT_LENGTH - 1]}…"


async def _pure_run_mapping(client_store: ClientStore | None) -> dict[str, tuple[str, str]]:
    """Map each observed vendor Task id to the pure-A2A outer Task that owns it.

    The newest run wins: a Task can be continued by more than one run, and the latest attempt holds
    the outer Task the page should address.
    """
    if client_store is None:
        return {}
    try:
        runs = await client_store.list_runs(limit=500)
    except Exception:  # noqa: BLE001 - the picker must still show the EMS list
        _LOGGER.warning("could not read pure runs for the task picker", exc_info=True)
        return {}
    mapping: dict[str, tuple[str, str]] = {}
    for run in runs:
        # A direct standard-A2A run addresses the vendor Task itself; it has no outer Task to map.
        if (
            run.protocol != PROTOCOL_PURE
            or run.discovery == DISCOVERY_EMS
            or not run.downstream_task_id
            or not run.server_task_id
        ):
            continue
        mapping.setdefault(
            run.downstream_task_id,
            (run.server_task_id, run.server_context_id or ""),
        )
    return mapping


async def _annotate_server_tasks(
    client_store: ClientStore | None,
    rows: list[dict[str, object]],
) -> None:
    """Add the pure-A2A outer Task ids to the picker rows.

    In pure mode a picker row names the OSS Agent's downstream Task. The A2A peer the page may
    continue is the outer Task, and every pure run that observed the downstream already
    recorded both identities in the client store. Joining them here keeps the vendor task id (used
    for the EMS state checks) next to the id the A2A message must carry.
    """
    if client_store is None or not rows:
        return
    mapping = await _pure_run_mapping(client_store)
    for row in rows:
        pair = mapping.get(str(row.get("taskId") or ""))
        if pair is not None:
            row["serverTaskId"], row["serverContextId"] = pair


def build_ems_task_routes(
    *,
    config: SampleConfig,
    manager: RunManager,
    client_store: ClientStore | None,
) -> list[Route]:
    """Build the EMS task-list and cancel routes of the presentation."""

    async def ems_tasks(request: Request) -> Response:
        """Return the Tasks the Running-tasks picker may select.

        The list comes from the vendor EMS itself, not the local A2A task store: a Task can be
        modified while the EMS holds it in ``TASK_STATE_SUBMITTED`` or ``TASK_STATE_WORKING``,
        and any non-terminal Task, including ``TASK_STATE_INPUT_REQUIRED``, can be cancelled.
        ``state=active`` returns all three; ``state=working`` is kept for older callers and
        ``state=submitted`` returns only the newly accepted Tasks.
        """
        if config.discovery != DISCOVERY_EMS:
            return JSONResponse(
                {
                    "enabled": False,
                    "tasks": [],
                    "reason": "The task picker needs the real EMS discovery mode.",
                }
            )
        state = request.query_params.get("state", "modifiable").strip().lower()
        if state not in ("", "active", "modifiable", "working", "submitted"):
            return JSONResponse(
                {
                    "error": "state must be 'active', 'modifiable', 'working' or 'submitted'.",
                    "code": "unsupported_task_state",
                },
                status_code=400,
            )
        try:
            rows = await (
                list_active_tasks(config) if state == "active" else list_modifiable_tasks(config)
            )
        except EmsConfigError as exc:
            return JSONResponse({"error": str(exc), "code": "ems_not_configured"}, status_code=503)
        except EmsError as exc:
            return JSONResponse(
                {"error": f"The EMS task list could not be read: {exc}", "code": "ems_unavailable"},
                status_code=502,
            )
        if state == "working":
            rows = [row for row in rows if row.get("state") == EMS_WORKING_STATE]
        elif state == "submitted":
            rows = [row for row in rows if row.get("state") == EMS_SUBMITTED_STATE]
        await _annotate_server_tasks(client_store, rows)
        return JSONResponse(
            {
                "enabled": True,
                "states": sorted(ACTIVE_STATES if state == "active" else MODIFIABLE_STATES),
                "tasks": rows,
            }
        )

    async def cancel_ems_task_route(request: Request) -> Response:
        """Cancel one EMS Task and stop the local runs that track it.

        The EMS cancel comes first: when the vendor answers the known HTTP 503, the Task keeps
        running and no local run is stopped (the operator still sees the warning). A successful
        cancel then stops every in-process run whose remote or target Task is this one.
        """
        if config.discovery != DISCOVERY_EMS:
            return JSONResponse(
                {
                    "error": "Cancelling an EMS Task needs the real EMS discovery mode.",
                    "code": "ems_discovery_required",
                },
                status_code=400,
            )
        task_id = request.path_params["task_id"]
        try:
            cancelled = await cancel_ems_task(config, task_id)
        except EmsConfigError as exc:
            return JSONResponse({"error": str(exc), "code": "ems_not_configured"}, status_code=503)
        except EmsError as exc:
            if "HTTP 404" in str(exc):
                return JSONResponse(
                    {"error": "The Task does not exist on the EMS.", "code": "task_missing"},
                    status_code=404,
                )
            return JSONResponse(
                {"error": f"The Task could not be cancelled: {exc}", "code": "ems_unavailable"},
                status_code=502,
            )
        if not cancelled:
            return JSONResponse(
                {
                    "taskId": task_id,
                    "cancelled": False,
                    "supported": False,
                    "reason": "ems_cancel_unsupported",
                    "stoppedRuns": [],
                }
            )
        stopped: list[str] = []
        for run in manager.active_runs_for_task(task_id):
            if await manager.cancel(run.run_id, remote=False):
                stopped.append(run.run_id)
        return JSONResponse(
            {
                "taskId": task_id,
                "cancelled": True,
                "supported": True,
                "stoppedRuns": stopped,
            }
        )

    return [
        Route("/api/ems/tasks", ems_tasks),
        Route("/api/ems/tasks/{task_id}/cancel", cancel_ems_task_route, methods=["POST"]),
    ]


__all__ = [
    "ACTIVE_STATES",
    "MODIFIABLE_STATES",
    "EMS_INPUT_REQUIRED_STATE",
    "EMS_SUBMITTED_STATE",
    "EMS_WORKING_STATE",
    "cancel_ems_task",
    "list_active_tasks",
    "list_modifiable_tasks",
    "read_task",
]
