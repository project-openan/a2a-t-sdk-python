"""LangSmith trace read-back for the tester's token / latency metrics.

LangSmith stores one run per OpenTelemetry span (plus LangSmith's own runs). The tester metrics
module consumes the observation-row shape used by the vendored Langfuse reader, so this module
maps LangSmith runs to that shape, reusing ``console.tester.langfuse_export.metrics``.

The reader is read-only and fail-open: a missing run, an HTTP error or an unavailable project
raises to the caller (which turns it into an empty cell plus a report note).
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

import requests

from console.tester.langfuse_export.metrics import build_metrics
from console.tester.langfuse_export.models import TraceSummary
from console.tester.langfuse_export.normalize import build_tree, derive_summary, parse_dt
from console.tester.langsmith_export.config import LangSmithConfig

TRACE_ID_RE = re.compile(
    r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_PAGES = 50
RUN_SELECTS = (
    "ID",
    "NAME",
    "RUN_TYPE",
    "STATUS",
    "START_TIME",
    "END_TIME",
    "ERROR",
    "EXTRA",
    "METADATA",
    "INPUTS",
    "OUTPUTS",
    "PARENT_RUN_IDS",
    "PROJECT_ID",
    "TRACE_ID",
    "DOTTED_ORDER",
    "IS_ROOT",
    "PROMPT_TOKENS",
    "COMPLETION_TOKENS",
    "TOTAL_TOKENS",
    "PROMPT_TOKEN_DETAILS",
    "COMPLETION_TOKEN_DETAILS",
    "TAGS",
    "THREAD_ID",
)


class ExportError(RuntimeError):
    """Base error of the LangSmith read-back."""


class AuthError(ExportError):
    """Authentication or workspace permission failure."""


class NotFoundError(ExportError):
    """Trace or project not found."""


class NetworkError(ExportError):
    """Transport failure after retries."""


@dataclass
class _Collected:
    rows: list[dict[str, Any]]
    summary: TraceSummary | None
    warnings: list[str]


def parse_trace_input(value: str) -> tuple[str, str | None]:
    """Return ``(trace_id, url_host)`` from a raw UUID/32-hex id or a LangSmith trace URL."""
    text = (value or "").strip()
    if not text:
        raise ExportError("empty trace id")
    if text.startswith("http://") or text.startswith("https://"):
        parts = urlsplit(text)
        segments = [unquote(segment) for segment in parts.path.split("/") if segment]
        trace_id = None
        for index, segment in enumerate(segments):
            if segment in ("trace", "r", "runs") and index + 1 < len(segments):
                candidate = segments[index + 1]
                if TRACE_ID_RE.match(candidate):
                    trace_id = candidate
                    break
        if trace_id is None:
            for segment in reversed(segments):
                if TRACE_ID_RE.match(segment):
                    trace_id = segment
                    break
        if trace_id is None:
            raise ExportError(f"cannot parse trace id from URL: {value}")
        return trace_id, f"{parts.scheme}://{parts.netloc}"
    if not TRACE_ID_RE.match(text):
        raise ExportError(f"invalid trace id: {value!r} (expected UUID or 32 hex characters)")
    return text, None


class LangSmithClient:
    """Bounded-retry JSON client of the LangSmith public API."""

    def __init__(self, config: LangSmithConfig) -> None:
        self.config = config
        self.session = requests.Session()
        if config.no_proxy:
            self.session.trust_env = False
        if config.proxy:
            self.session.proxies.update({"http": config.proxy, "https": config.proxy})
        if config.insecure:
            self.session.verify = False
        elif config.cacert:
            self.session.verify = config.cacert
        self.session.headers.update(config.headers())
        self._project_id = config.project_id
        self._project_id_resolved = bool(config.project_id)

    def close(self) -> None:
        self.session.close()

    def _sleep(self, attempt: int, retry_after: str | None) -> None:
        if retry_after:
            try:
                delay = min(float(retry_after), 60.0)
            except ValueError:
                delay = 0.0
        else:
            delay = (2 ** (attempt - 1)) * random.uniform(0.8, 1.2)
        if delay > 0:
            time.sleep(delay)

    def get_json(self, path: str, params: Any = None) -> Any:
        url = f"{self.config.host}{path}"
        timeout = (self.config.connect_timeout, self.config.read_timeout)
        last_exc: Exception | None = None
        for attempt in range(1, self.config.max_attempts + 1):
            try:
                response = self.session.get(url, params=params, timeout=timeout)
                status = response.status_code
                if status in RETRY_STATUS and attempt < self.config.max_attempts:
                    self._sleep(attempt, response.headers.get("Retry-After"))
                    continue
                if status in RETRY_STATUS:
                    raise NetworkError(
                        f"retry exhausted for {path}: last HTTP status {status} after "
                        f"{self.config.max_attempts} attempts"
                    )
                if status in (401, 403):
                    raise AuthError(
                        f"authentication failed (HTTP {status}) for {self.config.host}; "
                        "check the LangSmith key and workspace"
                    )
                if status == 404:
                    raise NotFoundError(f"not found: {path}")
                if status >= 400:
                    snippet = response.text[:300].replace("\n", " ")
                    raise ExportError(f"HTTP {status} for {path}: {snippet}")
                return response.json()
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_exc = exc
                if attempt < self.config.max_attempts:
                    self._sleep(attempt, None)
                    continue
                raise NetworkError(
                    f"network error for {self.config.host}{path}: {type(exc).__name__}"
                ) from exc
        if last_exc is not None:
            raise NetworkError(f"network error for {self.config.host}{path}: {type(last_exc).__name__}")
        raise NetworkError(f"request failed for {self.config.host}{path}")

    def resolve_project_id(self) -> str:
        if self._project_id_resolved:
            return self._project_id
        self._project_id_resolved = True
        if self.config.uses_agent_addressing:
            agents = self.get_json("/api/v1/agents")
            items = agents.get("items") if isinstance(agents, dict) else agents
            for agent in items or []:
                if not isinstance(agent, dict) or agent.get("id") != self.config.agent_id:
                    continue
                for environment in agent.get("environments") or []:
                    if not isinstance(environment, dict):
                        continue
                    if str(environment.get("environment") or "").lower() == self.config.agent_environment.lower():
                        project_id = str(environment.get("tracer_session_id") or "")
                        if project_id:
                            self._project_id = project_id
                            return project_id
            raise NotFoundError(
                f"LangSmith agent {self.config.agent_id!r} has no environment "
                f"{self.config.agent_environment!r}"
            )
        sessions = self.get_json("/api/v1/sessions", {"name": self.config.project, "limit": 1})
        if isinstance(sessions, list) and sessions and isinstance(sessions[0], dict):
            self._project_id = str(sessions[0].get("id") or "")
        if not self._project_id:
            raise NotFoundError(f"LangSmith project not found: {self.config.project!r}")
        return self._project_id

    def fetch_trace_runs(self, trace_id: str) -> list[dict[str, Any]]:
        project_id = self.resolve_project_id()
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params: list[tuple[str, Any]] = [
                ("project_id", project_id),
                ("page_size", 100),
                *[("selects", select) for select in RUN_SELECTS],
            ]
            if cursor:
                params.append(("cursor", cursor))
            body = self.get_json(f"/api/v2/traces/{trace_id}/runs", params)
            items = body.get("items") if isinstance(body, dict) else None
            if isinstance(items, list):
                rows.extend(item for item in items if isinstance(item, dict))
            cursor = body.get("next_cursor") if isinstance(body, dict) else None
            if not cursor:
                break
        if not rows:
            raise NotFoundError(f"trace not found or no runs yet: {trace_id}")
        return rows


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


def _run_row(run: dict[str, Any], trace_id: str) -> dict[str, Any]:
    parent_id = _parent_id(run)
    parent_run_ids = run.get("parent_run_ids")
    if not isinstance(parent_run_ids, list):
        parent_run_ids = [parent_id] if parent_id else []
    raw_meta = run.get("extra") if isinstance(run.get("extra"), dict) else {}
    metadata_source = raw_meta.get("metadata") if isinstance(raw_meta.get("metadata"), dict) else {}
    metadata = _flatten(dict(metadata_source))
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
    if run_type == "llm":
        row_type = "GENERATION"
    elif run_type == "tool":
        row_type = "TOOL"
    elif "a2a-t-server" in scope and name == "SendMessage":
        row_type = "AGENT"
    elif name in {"SendMessage-pushNotification", "SendMessage-negotiation"}:
        row_type = "GENERATION"
    else:
        row_type = "SPAN"
    if "a2a-t-server" in scope and not metadata.get("side"):
        metadata["side"] = "server"

    prompt = _int(run.get("prompt_tokens"))
    completion = _int(run.get("completion_tokens"))
    total = _int(run.get("total_tokens"))
    prompt_details = _token_details(run.get("prompt_token_details"))
    cached = _cached_from_details(prompt_details)
    if cached is None:
        cached = _int(metadata.get("attributes.gen_ai.usage.cache_read.input_tokens"))
    if cached is None:
        cached = _int(metadata.get("gen_ai.usage.cache_read.input_tokens"))
    if cached is None:
        cached = _int(metadata.get("tokens.cached"))
    if prompt is None:
        prompt = _int(metadata.get("attributes.gen_ai.usage.input_tokens")) or _int(
            metadata.get("gen_ai.usage.input_tokens")
        )
    if completion is None:
        completion = _int(metadata.get("attributes.gen_ai.usage.output_tokens")) or _int(
            metadata.get("gen_ai.usage.output_tokens")
        )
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
        "traceId": str(run.get("trace_id") or trace_id),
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
        "isRootObservation": len(parent_run_ids) == 0,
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
    return str(parent_id) if parent_id else None


def _collect(config: LangSmithConfig, trace_id: str, url_host: str | None) -> _Collected:
    warnings: list[str] = []
    if url_host and url_host.rstrip("/") != config.host.rstrip("/"):
        warnings.append(
            f"URL host {url_host} differs from configured host {config.host}; using configured host"
        )
    client = LangSmithClient(config)
    try:
        runs = client.fetch_trace_runs(trace_id)
    finally:
        client.close()
    rows = [_run_row(run, trace_id) for run in runs]
    rows.sort(key=lambda row: (row.get("startTime") or "", row.get("id") or ""))
    roots, tree_warnings = build_tree(rows, trace_id)
    warnings.extend(tree_warnings)
    observations = [obs for root in roots for obs in _walk(root)]
    summary, summary_warnings = derive_summary(observations, roots, 0, trace_id)
    warnings.extend(summary_warnings)
    return _Collected(rows=rows, summary=summary, warnings=warnings)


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
    trace_id, url_host = parse_trace_input(trace_id)
    collected = _collect(config, trace_id, url_host)
    metrics = build_metrics(
        collected.rows,
        trace_id=trace_id,
        summary=collected.summary,
        run_id=run_id,
    )
    return {"metrics": metrics, "warnings": collected.warnings + list(metrics.get("warnings") or [])}


__all__ = ["LangSmithClient", "export_metrics", "parse_trace_input"]
