"""LangSmith trace collection helpers ported from the reference exporter.

The current cloud API exposes trace listings through
``GET /api/v2/traces/{trace_id}/runs``. Older self-hosted deployments support
the legacy ``POST /api/v1/runs/query`` body instead. ``auto`` tries v2 first
and falls back only for endpoint/parameter ``400/404/405/422/501`` responses;
auth and network failures are never hidden.

LangSmith's native OTel ingestion derives run IDs from OTel span IDs, so an
OpenTelemetry trace ID is stored in run metadata as ``OTEL_TRACE_ID`` instead
of being the LangSmith trace ID. ``find_trace_by_otel_id`` resolves it with one
lightweight server-side metadata-filtered query.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from console.tester.langsmith_export.client import (
    RUN_SELECTS,
    ApiError,
    AuthError,
    ExportError,
    NotFoundError,
    _fallback_eligible,
    find_project_id_by_name,
)
from console.tester.langsmith_export.config import canonical_uuid, is_uuid

if TYPE_CHECKING:
    from console.tester.langsmith_export.client import LangSmithClient

TRACE_PAGE_SIZE = 100
MAX_TRACE_PAGES = 50
MAX_TRACE_ROWS = MAX_TRACE_PAGES * TRACE_PAGE_SIZE
MAX_PROJECT_PAGES = 20
OTEL_QUERY_PAGE_SIZE = 5
OTEL_LOOKUP_SELECTS: tuple[str, ...] = (
    "ID",
    "TRACE_ID",
    "PROJECT_ID",
    "START_TIME",
    "PARENT_RUN_IDS",
    "RUN_TYPE",
    "DOTTED_ORDER",
)

# Close to the SDK's list_runs default (the most compatible legacy selection).
V1_SELECT: tuple[str, ...] = (
    "app_path",
    "completion_cost",
    "completion_tokens",
    "dotted_order",
    "end_time",
    "error",
    "events",
    "extra",
    "feedback_stats",
    "first_token_time",
    "id",
    "inputs",
    "manifest",
    "name",
    "outputs",
    "parent_run_id",
    "parent_run_ids",
    "prompt_cost",
    "prompt_tokens",
    "reference_example_id",
    "run_type",
    "s3_urls",
    "serialized",
    "session_id",
    "start_time",
    "status",
    "tags",
    "total_cost",
    "total_tokens",
    "trace_id",
)

TRUNCATION_WARNING = "trace run page limit reached; the export may be incomplete"


def _rfc3339(value: datetime) -> str:
    utc = value.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _trace_window() -> tuple[str, str]:
    """Return the widest safe LangSmith trace listing window."""
    now = datetime.now(timezone.utc)
    return _rfc3339(now - timedelta(days=399)), _rfc3339(now + timedelta(days=1))


def _dedupe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        run_id = row.get("id")
        if isinstance(run_id, str):
            if run_id in seen:
                continue
            seen.add(run_id)
        unique.append(row)
    return unique


def _trim_to_cap(
    rows: list[dict[str, Any]], warnings: list[str]
) -> tuple[list[dict[str, Any]], bool]:
    if len(rows) > MAX_TRACE_ROWS:
        warnings.append(TRUNCATION_WARNING)
        return rows[:MAX_TRACE_ROWS], True
    return rows, False


def _items_of(payload: Any, key: str, context: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ApiError(f"unexpected {context} response: expected a JSON object")
    items = payload.get(key)
    if items is None:
        return []
    if not isinstance(items, list):
        raise ApiError(f"unexpected {context} response: {key} is not a list")
    return [item for item in items if isinstance(item, dict)]


def _fetch_trace_v2(
    client: LangSmithClient,
    trace_id: str,
    project_id: str,
    warnings: list[str],
) -> list[dict[str, Any]]:
    path = f"/api/v2/traces/{quote(trace_id, safe='')}/runs"
    min_start, max_start = _trace_window()
    base_params: dict[str, Any] = {
        "project_id": project_id,
        "page_size": TRACE_PAGE_SIZE,
        "selects": list(RUN_SELECTS),
        "min_start_time": min_start,
        "max_start_time": max_start,
    }
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(MAX_TRACE_PAGES):
        params = dict(base_params)
        if cursor:
            params["cursor"] = cursor
        payload = client.get_json(path, params=params)
        items = _items_of(payload, "items", "trace")
        rows.extend(items)
        rows = _dedupe_rows(rows)
        rows, over_cap = _trim_to_cap(rows, warnings)
        if over_cap:
            return rows
        next_cursor = payload.get("next_cursor") if isinstance(payload, dict) else None
        cursor = next_cursor if isinstance(next_cursor, str) and next_cursor else None
        if not cursor:
            return rows
    warnings.append(TRUNCATION_WARNING)
    return rows


def _fetch_trace_v1(
    client: LangSmithClient,
    trace_id: str,
    project_id: str | None,
    warnings: list[str],
) -> list[dict[str, Any]]:
    min_start, max_start = _trace_window()
    body: dict[str, Any] = {
        "trace": trace_id,
        "select": list(V1_SELECT),
        "limit": TRACE_PAGE_SIZE,
        "start_time": min_start,
        "end_time": max_start,
    }
    if project_id:
        body["session"] = [project_id]
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(MAX_TRACE_PAGES):
        page_body = dict(body)
        if cursor:
            page_body["cursor"] = cursor
        payload = client.post_json("/api/v1/runs/query", json_body=page_body)
        cursors: dict[str, Any] = {}
        if isinstance(payload, dict):
            items = payload.get("runs")
            if isinstance(payload.get("cursors"), dict):
                cursors = payload["cursors"]
        elif isinstance(payload, list):
            items = payload
        else:
            raise ApiError("unexpected runs query response")
        if items is None:
            items = []
        elif not isinstance(items, list):
            raise ApiError("unexpected runs query response: runs is not a list")
        rows.extend(item for item in items if isinstance(item, dict))
        rows = _dedupe_rows(rows)
        rows, over_cap = _trim_to_cap(rows, warnings)
        if over_cap:
            return rows
        next_cursor = cursors.get("next")
        cursor = next_cursor if isinstance(next_cursor, str) and next_cursor else None
        if not cursor:
            return rows
    warnings.append(TRUNCATION_WARNING)
    return rows


def fetch_trace_runs(
    client: LangSmithClient,
    trace_id: str,
    *,
    project_id: str | None = None,
    warnings: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch every run of one trace (v2 first, legacy v1 fallback)."""
    warnings = warnings if warnings is not None else []
    resolved_project = project_id
    if resolved_project is None:
        try:
            resolved_project = client.resolve_project_id()
        except NotFoundError:
            resolved_project = None
    if resolved_project:
        try:
            rows = _fetch_trace_v2(client, trace_id, resolved_project, warnings)
        except (NotFoundError, ApiError) as exc:
            if not _fallback_eligible(exc):
                raise
        else:
            if rows:
                return rows
            raise NotFoundError(f"trace not found or no runs yet: {trace_id}")
    rows = _fetch_trace_v1(client, trace_id, resolved_project, warnings)
    if not rows:
        raise NotFoundError(f"trace not found or no runs yet: {trace_id}")
    return rows


def _project_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        items = payload.get("items")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def fetch_root_run(
    client: LangSmithClient,
    lookup_id: str,
    project_hint: str | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch the run named by an input id to learn its trace/project IDs.

    A bare trace ID equals the root run ID in LangSmith. If a UI link points at
    a child run, this returns that run and its ``trace_id`` still selects the
    whole trace for the follow-up listing.
    """
    warnings = warnings if warnings is not None else []
    path_id = quote(lookup_id, safe="")
    first_error: ExportError | None = None
    try:
        payload = client.get_json(f"/api/v1/runs/{path_id}")
        if isinstance(payload, dict):
            return payload
        raise ApiError("unexpected run response: expected a JSON object")
    except (NotFoundError, ApiError) as exc:
        if not _fallback_eligible(exc):
            raise
        first_error = exc

    project_id: str | None = None
    if project_hint:
        if is_uuid(project_hint):
            project_id = canonical_uuid(project_hint)
        else:
            try:
                project_id = find_project_id_by_name(client, project_hint)
            except AuthError:
                raise
            except ExportError as exc:
                warnings.append(f"project lookup failed: {type(exc).__name__}")
                project_id = None
            if project_id is None:
                warnings.append(f"project hint not found: {project_hint}")
    if project_id:
        try:
            payload = client.get_json(
                f"/api/v2/runs/{path_id}",
                params={"project_id": project_id, "selects": list(RUN_SELECTS)},
            )
            if isinstance(payload, dict):
                return payload
            raise ApiError("unexpected run response: expected a JSON object")
        except NotFoundError as exc:
            raise NotFoundError(f"run or trace not found: {lookup_id}") from exc
    raise NotFoundError(f"run or trace not found: {lookup_id}") from first_error


def list_project_ids(client: LangSmithClient) -> list[str]:
    """List project/session IDs visible to the key (v2 cursor pagination)."""
    project_ids: list[str] = []
    cursor: str | None = None
    for _ in range(MAX_PROJECT_PAGES):
        params: dict[str, Any] = {"page_size": 100}
        if cursor:
            params["cursor"] = cursor
        payload = client.get_json("/api/v2/sessions", params=params)
        items = _items_of(payload, "items", "sessions")
        for item in items:
            if item.get("id"):
                project_ids.append(canonical_uuid(str(item["id"])))
        next_cursor = payload.get("next_cursor") if isinstance(payload, dict) else None
        cursor = next_cursor if isinstance(next_cursor, str) and next_cursor else None
        if not cursor:
            break
    return list(dict.fromkeys(project_ids))


def find_trace_by_otel_id(
    client: LangSmithClient,
    otel_trace_id: str,
    warnings: list[str] | None = None,
    project_ids: list[str] | None = None,
) -> dict[str, Any] | None:
    """Resolve an OpenTelemetry trace ID to a LangSmith trace/project.

    LangSmith's native OTel ingestion derives run IDs from OTel *span* IDs, so
    the OTel trace ID is not the LangSmith trace/root-run ID. It is stored in
    run metadata as ``OTEL_TRACE_ID``; query that field across accessible
    projects. Returns ``{trace_id, project_id, run}`` or ``None``.
    """
    warnings = warnings if warnings is not None else []
    hex_id = str(otel_trace_id).replace("-", "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", hex_id):
        return None
    project_ids = list(project_ids) if project_ids is not None else list_project_ids(client)
    if not project_ids:
        return None
    now = datetime.now(timezone.utc)
    min_start = _rfc3339(now - timedelta(days=399))
    max_start = _rfc3339(now + timedelta(days=1))
    candidates = [hex_id.lower()]
    if hex_id.upper() not in candidates:
        candidates.append(hex_id.upper())
    matches: list[dict[str, Any]] = []
    seen_run_ids: set[str] = set()
    for value in candidates:
        body: dict[str, Any] = {
            "project_ids": project_ids,
            "filter": f"metadata.OTEL_TRACE_ID:{value}",
            "min_start_time": min_start,
            "max_start_time": max_start,
            "selects": list(OTEL_LOOKUP_SELECTS),
            "page_size": OTEL_QUERY_PAGE_SIZE,
        }
        payload = client.post_json("/api/v2/runs/query", json_body=body)
        items = _items_of(payload, "items", "OTel lookup")
        for item in items:
            run_id = item.get("id")
            if isinstance(run_id, str):
                if run_id in seen_run_ids:
                    continue
                seen_run_ids.add(run_id)
            matches.append(item)
        if matches:
            break
    if not matches:
        return None

    traces: dict[str, dict[str, Any]] = {}
    for row in matches:
        trace_id = row.get("trace_id")
        if not trace_id:
            continue
        entry = traces.setdefault(
            str(trace_id),
            {"trace_id": str(trace_id), "project_id": None, "runs": []},
        )
        entry["runs"].append(row)
        if entry["project_id"] is None:
            project_id = row.get("project_id") or row.get("session_id")
            if project_id:
                entry["project_id"] = canonical_uuid(str(project_id))
    if not traces:
        return None

    def trace_key(entry: dict[str, Any]) -> str:
        return min(
            (str(row.get("start_time") or "9999") for row in entry["runs"]),
            default="9999",
        )

    chosen = min(traces.values(), key=trace_key)
    if len(traces) > 1:
        warnings.append(
            f"multiple LangSmith traces share OTEL_TRACE_ID {hex_id}; "
            f"using {chosen['trace_id']}"
        )
    roots = [
        row
        for row in chosen["runs"]
        if not row.get("parent_run_ids") and not row.get("parent_run_id")
    ]
    run = min(
        roots or chosen["runs"],
        key=lambda row: str(row.get("start_time") or "9999"),
    )
    return {
        "trace_id": canonical_uuid(chosen["trace_id"]),
        "project_id": chosen["project_id"],
        "run": run,
    }


__all__ = [
    "TRUNCATION_WARNING",
    "fetch_root_run",
    "fetch_trace_runs",
    "find_trace_by_otel_id",
    "list_project_ids",
]
