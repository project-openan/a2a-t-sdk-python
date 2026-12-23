"""LangSmith trace read-back for the tester's token / latency metrics.

LangSmith stores one run per OpenTelemetry span (plus LangSmith's own runs). The tester metrics
module consumes the observation-row shape used by the vendored Langfuse reader, so this module
maps LangSmith runs to that shape, reusing ``console.tester.langfuse_export.metrics``.

The reader is read-only and fail-open: a missing run, an HTTP error or an unavailable project
raises to the caller (which turns it into an empty cell plus a report note).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from console.tester.langfuse_export.metrics import build_metrics, is_server_service
from console.tester.langfuse_export.models import TraceSummary
from console.tester.langfuse_export.normalize import build_tree, derive_summary, parse_dt
from console.tester.langsmith_export.backend import fetch_root_run, find_trace_by_otel_id
from console.tester.langsmith_export.client import (
    TRACE_ID_RE,
    ApiError,
    AuthError,
    ExportError,
    LangSmithClient,
    NetworkError,
    NotFoundError,
    find_project_id_by_name,
)
from console.tester.langsmith_export.config import LangSmithConfig, canonical_uuid


@dataclass
class _Collected:
    trace_id: str
    rows: list[dict[str, Any]]
    summary: TraceSummary | None
    warnings: list[str]


_TRACE_MARKERS = {"traces", "trace", "t", "runs", "run", "r"}
_PROJECT_MARKERS = {"projects", "project"}


def _canonical_trace_id(value: str) -> str | None:
    text = (value or "").strip()
    if not TRACE_ID_RE.match(text):
        return None
    return canonical_uuid(text)


def _query_value(query: dict[str, list[str]], names: set[str]) -> str | None:
    for key, values in query.items():
        if key.lower() not in names:
            continue
        for value in values:
            if value and value.strip():
                return value.strip()
    return None


def parse_trace_input(value: str) -> tuple[str, str | None]:
    """Return ``(trace_id, url_host)`` from a raw UUID/32-hex id or a LangSmith trace URL."""
    text = (value or "").strip()
    if not text:
        raise ExportError("empty trace id")
    if text.startswith("http://") or text.startswith("https://"):
        parts = urlsplit(text)
        query = parse_qs(parts.query, keep_blank_values=False)
        query_trace = _query_value(query, {"traceid", "trace_id", "trace"})
        trace_id = _canonical_trace_id(query_trace) if query_trace else None
        segments = [unquote(segment) for segment in parts.path.split("/") if segment]
        if trace_id is None:
            for index, segment in enumerate(segments):
                if segment.lower() not in _TRACE_MARKERS or index + 1 >= len(segments):
                    continue
                candidate = _canonical_trace_id(segments[index + 1])
                if candidate:
                    trace_id = candidate
                    break
        if trace_id is None and not any(segment.lower() in _PROJECT_MARKERS for segment in segments):
            if segments:
                trace_id = _canonical_trace_id(segments[-1])
        if trace_id is None:
            raise ExportError(f"cannot parse trace id from URL: {value}")
        return trace_id, f"{parts.scheme}://{parts.netloc}"
    trace_id = _canonical_trace_id(text)
    if trace_id is None:
        raise ExportError(f"invalid trace id: {value!r} (expected UUID or 32 hex characters)")
    return trace_id, None


def parse_project_hint(value: str) -> str | None:
    """Return the project id/name hinted by a LangSmith UI URL, or ``None``."""
    text = (value or "").strip()
    if not (text.startswith("http://") or text.startswith("https://")):
        return None
    parts = urlsplit(text)
    query = parse_qs(parts.query, keep_blank_values=False)
    query_project = _query_value(query, {"projectid", "project_id", "project"})
    if query_project:
        return query_project
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    for index, segment in enumerate(segments):
        if segment.lower() not in _PROJECT_MARKERS or index + 1 >= len(segments):
            continue
        candidate = segments[index + 1]
        if candidate.lower() == "p":
            if index + 2 < len(segments):
                return segments[index + 2]
            continue
        return candidate
    return None


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _json_maybe(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text[0] not in "{[":
        return value
    try:
        return json.loads(text)
    except ValueError:
        return value


def _flatten(metadata: dict[str, Any], prefix: str = "", target: dict[str, Any] | None = None) -> dict[str, Any]:
    """Flatten nested metadata to the dotted-key shape the Langfuse API returns."""
    out = target if target is not None else {}
    for raw_key, raw_value in metadata.items():
        key = f"{prefix}{raw_key}" if prefix else str(raw_key)
        value = _json_maybe(raw_value)
        if isinstance(value, dict):
            if not value and "." not in key:
                out[key] = value
                continue
            _flatten(value, f"{key}.", out)
            out.setdefault(key, value)
        else:
            out[key] = value
    return out


def _token_details(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        raw = value.get("raw") if isinstance(value.get("raw"), dict) else value
        return {str(key): item for key, item in raw.items()}
    return {}


def _cached_from_details(details: dict[str, Any]) -> int | None:
    for key in (
        "cache_read",
        "cache_read_input_tokens",
        "cached_tokens",
        "cached",
        "input_cached",
        "input_cached_tokens",
    ):
        value = _int(details.get(key))
        if value is not None:
            return value
    return None


def _iso_time(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z") or re.search(r"[+-]\d{2}:?\d{2}$", text):
        return text
    return f"{text}Z"


def _first_start(rows: list[dict[str, Any]]) -> str | None:
    starts = [row.get("startTime") for row in rows if isinstance(row.get("startTime"), str)]
    return min(starts) if starts else None


def _duration_ms(row: dict[str, Any]) -> int | None:
    start = parse_dt(row.get("startTime"))
    end = parse_dt(row.get("endTime"))
    if start is None or end is None:
        return None
    return int(round((end - start).total_seconds() * 1000))


def _scope_of(metadata: dict[str, Any]) -> str:
    return " ".join(
        str(metadata.get(key) or "")
        for key in (
            "scope.name",
            "resourceAttributes.service.name",
            "otel.resource.service.name",
            "service.name",
        )
    ).lower()


_UUID_SEGMENT_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32})$"
)


def _uuid_from_segment(segment: str) -> str | None:
    match = _UUID_SEGMENT_RE.search(segment or "")
    if not match:
        return None
    return canonical_uuid(match.group(1))


def _parent_from_dotted_order(dotted_order: Any) -> str | None:
    if not isinstance(dotted_order, str) or not dotted_order.strip():
        return None
    parts = [part for part in dotted_order.strip().split(".") if part]
    if len(parts) < 2:
        return None
    return _uuid_from_segment(parts[-2])


def _trace_from_dotted_order(dotted_order: Any) -> str | None:
    if not isinstance(dotted_order, str) or not dotted_order.strip():
        return None
    parts = [part for part in dotted_order.strip().split(".") if part]
    return _uuid_from_segment(parts[0]) if parts else None


def _run_row(run: dict[str, Any], trace_id: str) -> dict[str, Any]:
    parent_id = _parent_id(run)
    raw_meta = run.get("extra") if isinstance(run.get("extra"), dict) else {}
    metadata_source = raw_meta.get("metadata") if isinstance(raw_meta.get("metadata"), dict) else {}
    top_meta = run.get("metadata") if isinstance(run.get("metadata"), dict) else {}
    merged_meta = dict(metadata_source)
    merged_meta.update(top_meta)
    metadata = _flatten(merged_meta)
    # LangSmith OTel ingestion names the resource service attribute
    # ``otel.resource.service.name``; the metrics module reads the Langfuse spelling.
    service_name = metadata.get("otel.resource.service.name") or metadata.get("service.name")
    if service_name:
        metadata["resourceAttributes.service.name"] = service_name
        if not metadata.get("scope.name"):
            metadata["scope.name"] = service_name
    # Server SDK spans carry no sample runId; alias the sample attribute provider's keys.
    if not metadata.get("runId"):
        sample_run = metadata.get("sample.run.id") or metadata.get("langsmith.metadata.sample.run.id")
        if sample_run:
            metadata["runId"] = sample_run
    if not metadata.get("conversationId"):
        sample_conversation = metadata.get(
            "sample.conversation.id"
        ) or metadata.get("langsmith.metadata.sample.conversation.id")
        if sample_conversation:
            metadata["conversationId"] = sample_conversation
    # The nested ``detail`` payload may arrive as a JSON string through OTel attributes.
    detail = metadata.get("detail")
    parsed_detail = _json_maybe(detail)
    if isinstance(parsed_detail, dict):
        metadata["detail"] = parsed_detail
        for key, value in parsed_detail.items():
            metadata.setdefault(f"detail.{key}", value)
    # Any bare GenAI attribute becomes addressable under the Langfuse OTel namespace too.
    for key in list(metadata.keys()):
        if key.startswith("gen_ai.") and f"attributes.{key}" not in metadata:
            metadata[f"attributes.{key}"] = metadata[key]

    name = str(run.get("name") or "")
    run_type = str(run.get("run_type") or "").lower()
    scope = _scope_of(metadata)
    server_span = is_server_service(scope)
    if run_type == "llm":
        row_type = "GENERATION"
    elif run_type == "tool":
        row_type = "TOOL"
    elif server_span and name.startswith("SendMessage"):
        row_type = "AGENT"
    elif name in {"SendMessage-pushNotification", "SendMessage-negotiation"}:
        row_type = "GENERATION"
    else:
        row_type = "SPAN"
    if server_span and not metadata.get("side"):
        metadata["side"] = "server"

    prompt = _int(run.get("prompt_tokens"))
    completion = _int(run.get("completion_tokens"))
    total = _int(run.get("total_tokens"))
    prompt_details = _token_details(run.get("prompt_token_details"))
    cached = _cached_from_details(prompt_details)
    if cached is None:
        for key in (
            "tokens.input_cached",
            "tokens.cached_input",
            "tokens.cache_read",
            "attributes.gen_ai.usage.cache_read.input_tokens",
            "gen_ai.usage.cache_read.input_tokens",
            "attributes.gen_ai.usage.input_cached_tokens",
            "tokens.cached",
        ):
            cached = _int(metadata.get(key))
            if cached is not None:
                break
    if prompt is None:
        prompt = _int(metadata.get("tokens.input"))
    if prompt is None:
        prompt = _int(metadata.get("attributes.gen_ai.usage.input_tokens")) or _int(
            metadata.get("gen_ai.usage.input_tokens")
        )
    if completion is None:
        completion = _int(metadata.get("tokens.output"))
    if completion is None:
        completion = _int(metadata.get("attributes.gen_ai.usage.output_tokens")) or _int(
            metadata.get("gen_ai.usage.output_tokens")
        )
    if total is None:
        total = _int(metadata.get("tokens.total"))
    if total is None:
        total = _int(metadata.get("attributes.gen_ai.usage.total_tokens")) or _int(
            metadata.get("gen_ai.usage.total_tokens")
        )
    usage_details: dict[str, int] | None = None
    if prompt is not None or completion is not None or total is not None or cached:
        prompt = prompt or 0
        completion = completion or 0
        cached = cached or 0
        if total is None:
            total = prompt + completion
        non_cached_input = max(prompt - cached, 0)
        usage_details = {
            "input": non_cached_input,
            "input_cached": cached,
            "output": completion,
            "total": total,
        }
        # Mirror the Langfuse API's OTel attribute so prompt_input_tokens resolves gross input.
        if prompt:
            metadata["attributes.gen_ai.usage.input_tokens"] = str(prompt)
        if completion:
            metadata["attributes.gen_ai.usage.output_tokens"] = str(completion)

    model = (
        str(
            metadata.get("ls_model_name")
            or metadata.get("model")
            or metadata.get("attributes.gen_ai.response.model")
            or metadata.get("attributes.gen_ai.request.model")
            or metadata.get("gen_ai.response.model")
            or metadata.get("gen_ai.request.model")
            or ""
        )
        or None
    )
    return {
        "id": str(run.get("id") or ""),
        "traceId": str(
            run.get("trace_id") or _trace_from_dotted_order(run.get("dotted_order")) or trace_id
        ),
        "parentObservationId": parent_id,
        "type": row_type,
        "name": name,
        "startTime": _iso_time(run.get("start_time")),
        "endTime": _iso_time(run.get("end_time")),
        "model": model,
        "usageDetails": usage_details,
        "inputUsage": prompt,
        "outputUsage": completion,
        "totalUsage": total,
        "metadata": metadata,
        "input": run.get("inputs"),
        "output": run.get("outputs"),
        "level": "ERROR" if run.get("error") else "DEFAULT",
        "statusMessage": run.get("error"),
        "isRootObservation": parent_id is None,
        "traceName": metadata.get("traceName"),
        "userId": metadata.get("userId"),
        "sessionId": run.get("session_id") or metadata.get("sessionId") or metadata.get("session_id"),
        "tags": run.get("tags"),
    }


def _parent_id(run: dict[str, Any]) -> str | None:
    parent_ids = run.get("parent_run_ids")
    if isinstance(parent_ids, list) and parent_ids:
        return str(parent_ids[-1])
    parent_id = run.get("parent_run_id")
    if parent_id:
        return str(parent_id)
    return _parent_from_dotted_order(run.get("dotted_order"))


def _lookup_project_ids(
    client: LangSmithClient, project_hint: str | None
) -> list[str] | None:
    """Return the project IDs to scope an OTel metadata lookup, when known."""
    if project_hint:
        candidate = canonical_uuid(project_hint)
        if TRACE_ID_RE.match(candidate):
            return [candidate]
        try:
            found = find_project_id_by_name(client, project_hint)
        except ExportError:
            found = None
        if found:
            return [found]
    try:
        return [client.resolve_project_id()]
    except ExportError:
        return None


def _collect(
    config: LangSmithConfig,
    trace_id: str,
    url_host: str | None,
    project_hint: str | None = None,
) -> _Collected:
    warnings: list[str] = []
    if url_host and url_host.rstrip("/") != config.host.rstrip("/"):
        warnings.append(
            f"URL host {url_host} differs from configured host {config.host}; using configured host"
        )
    client = LangSmithClient(config)
    resolved_trace_id = trace_id
    try:
        try:
            runs = client.fetch_trace_runs(trace_id)
        except NotFoundError as not_found:
            runs = None
            effective_hint = project_hint or config.project_id or config.project or None
            try:
                bootstrap = fetch_root_run(
                    client, trace_id, project_hint=effective_hint, warnings=warnings
                )
            except NotFoundError:
                bootstrap = None
            if bootstrap is not None:
                candidate_trace = str(
                    bootstrap.get("trace_id")
                    or _trace_from_dotted_order(bootstrap.get("dotted_order"))
                    or trace_id
                )
                candidate_project = bootstrap.get("project_id") or bootstrap.get("session_id")
                if candidate_trace != trace_id or candidate_project:
                    try:
                        runs = client.fetch_trace_runs(
                            candidate_trace,
                            project_id=str(candidate_project) if candidate_project else None,
                        )
                        resolved_trace_id = candidate_trace
                    except NotFoundError:
                        runs = None
            if runs is None:
                resolved = find_trace_by_otel_id(
                    client,
                    trace_id,
                    warnings=warnings,
                    project_ids=_lookup_project_ids(client, project_hint),
                )
                if resolved is None:
                    raise not_found
                resolved_trace_id = str(resolved["trace_id"])
                project_id = resolved.get("project_id")
                runs = client.fetch_trace_runs(
                    resolved_trace_id,
                    project_id=str(project_id) if project_id else None,
                )
        warnings.extend(client.warnings)
    finally:
        client.close()
    rows = [_run_row(run, resolved_trace_id) for run in runs]
    rows.sort(key=lambda row: (row.get("startTime") or "", row.get("id") or ""))
    roots, tree_warnings = build_tree(rows, resolved_trace_id)
    warnings.extend(tree_warnings)
    observations = [obs for root in roots for obs in _walk(root)]
    summary, summary_warnings = derive_summary(observations, roots, 0, resolved_trace_id)
    warnings.extend(summary_warnings)
    return _Collected(
        trace_id=resolved_trace_id,
        rows=rows,
        summary=summary,
        warnings=warnings,
    )


def _walk(obs: Any) -> list[Any]:
    values = [obs]
    for child in obs.children:
        values.extend(_walk(child))
    return values


def export_metrics(
    config: LangSmithConfig,
    trace_id: str,
    *,
    run_id: str | None = None,
    expand_metadata: list[str] | None = None,
) -> dict[str, Any]:
    """Return ``{"metrics": ..., "warnings": [...]}`` for one LangSmith trace."""
    del expand_metadata
    raw_input = trace_id
    trace_id, url_host = parse_trace_input(raw_input)
    project_hint = parse_project_hint(raw_input)
    collected = _collect(config, trace_id, url_host, project_hint)
    metrics = build_metrics(
        collected.rows,
        trace_id=collected.trace_id,
        summary=collected.summary,
        run_id=run_id,
    )
    return {"metrics": metrics, "warnings": collected.warnings + list(metrics.get("warnings") or [])}


__all__ = [
    "ApiError",
    "AuthError",
    "ExportError",
    "LangSmithClient",
    "NetworkError",
    "NotFoundError",
    "export_metrics",
    "parse_project_hint",
    "parse_trace_input",
]
