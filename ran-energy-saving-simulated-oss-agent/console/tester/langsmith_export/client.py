"""LangSmith HTTP client for the tester trace read-back.

The client mirrors the reference ``langsmith_export`` transport: API-key auth, no ambient
netrc credentials, bounded retries that honour ``Retry-After`` (seconds or HTTP-date),
cross-host redirect header stripping and explicit network/TLS settings.
"""

from __future__ import annotations

import random
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import requests

from console.tester.langsmith_export.config import LangSmithConfig, canonical_uuid

TRACE_ID_RE = re.compile(
    r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_FALLBACK_STATUSES = {400, 404, 405, 422, 501}
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_AFTER_CAP = 60.0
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


class ApiError(ExportError):
    """Non-auth HTTP or response-format error."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _no_ambient_auth(request: Any) -> Any:
    """Skip requests' implicit ``~/.netrc`` lookup; API auth uses ``X-Api-Key``."""
    return request


def _fallback_eligible(exc: BaseException) -> bool:
    return isinstance(exc, NotFoundError) or (
        isinstance(exc, ApiError) and exc.status in _FALLBACK_STATUSES
    )


def _project_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        items = payload.get("items")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def find_project_id_by_name(client: "LangSmithClient", name: str) -> str | None:
    """Resolve an exact project name to its ID (v2 cursor API, then legacy v1)."""
    try:
        payload = client.get_json("/api/v2/sessions", params={"name": name, "page_size": 20})
        items = _project_items(payload)
        for item in items:
            if item.get("name") == name and item.get("id"):
                return canonical_uuid(str(item["id"]))
        if items:
            # The API normally filters exactly; never pick a fuzzy match.
            return None
    except (NotFoundError, ApiError) as exc:
        if not _fallback_eligible(exc):
            raise
    payload = client.get_json("/api/v1/sessions", params={"name": name, "limit": 100})
    for item in _project_items(payload):
        if item.get("name") == name and item.get("id"):
            return canonical_uuid(str(item["id"]))
    return None


class _LangSmithSession(requests.Session):
    """Session that drops LangSmith auth headers on cross-host redirects."""

    def rebuild_auth(self, prepared_request: Any, response: Any) -> None:
        super().rebuild_auth(prepared_request, response)
        previous_url = getattr(getattr(response, "request", None), "url", None)
        if previous_url and self.should_strip_auth(previous_url, prepared_request.url):
            prepared_request.headers.pop("X-Api-Key", None)
            prepared_request.headers.pop("X-Tenant-Id", None)


class LangSmithClient:
    """Bounded-retry JSON client of the LangSmith public API."""

    def __init__(self, config: LangSmithConfig) -> None:
        self.config = config
        self.session = _LangSmithSession()
        self.session.auth = _no_ambient_auth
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
        self.warnings: list[str] = []

    def close(self) -> None:
        self.session.close()

    def _sleep(self, attempt: int, retry_after: str | None) -> None:
        delay = 0.0
        if retry_after:
            try:
                delay = min(float(retry_after), RETRY_AFTER_CAP)
            except ValueError:
                try:
                    when = parsedate_to_datetime(retry_after)
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    delay = max(
                        0.0,
                        min(
                            (when - datetime.now(timezone.utc)).total_seconds(),
                            RETRY_AFTER_CAP,
                        ),
                    )
                except (TypeError, ValueError, OverflowError):
                    delay = 0.0
        else:
            delay = (2 ** (attempt - 1)) * random.uniform(0.8, 1.2)
        if delay > 0:
            time.sleep(delay)

    def request_json(
        self,
        method: str,
        path: str,
        params: Any = None,
        json_body: Any = None,
    ) -> Any:
        url = f"{self.config.host}{path}"
        timeout = (self.config.connect_timeout, self.config.read_timeout)
        last_exc: Exception | None = None
        for attempt in range(1, self.config.max_attempts + 1):
            try:
                kwargs: dict[str, Any] = {"params": params, "timeout": timeout}
                if json_body is not None:
                    kwargs["json"] = json_body
                if self.config.proxy:
                    kwargs["proxies"] = {
                        "http": self.config.proxy,
                        "https": self.config.proxy,
                    }
                if self.config.insecure:
                    kwargs["verify"] = False
                elif self.config.cacert:
                    kwargs["verify"] = self.config.cacert
                response = self.session.request(method, url, **kwargs)
                status = response.status_code
                if status in RETRY_STATUS and attempt < self.config.max_attempts:
                    self._sleep(attempt, response.headers.get("Retry-After"))
                    continue
                if status in RETRY_STATUS:
                    raise NetworkError(
                        f"retry exhausted for {path}: last HTTP status {status} after "
                        f"{self.config.max_attempts} attempts"
                    )
                if status == 407:
                    raise AuthError(
                        "proxy authentication failed (HTTP 407); check the proxy credentials"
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
                    raise ApiError(f"HTTP {status} for {path}: {snippet}", status=status)
                try:
                    return response.json()
                except ValueError as exc:
                    raise ApiError(f"invalid JSON response for {path}", status=status) from exc
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_exc = exc
                if attempt < self.config.max_attempts:
                    self._sleep(attempt, None)
                    continue
                raise NetworkError(
                    f"network error for {self.config.host}{path}: {type(exc).__name__}"
                ) from exc
            except requests.RequestException as exc:
                raise NetworkError(
                    f"network error for {self.config.host}{path}: {type(exc).__name__}"
                ) from exc
        if last_exc is not None:
            raise NetworkError(
                f"network error for {self.config.host}{path}: {type(last_exc).__name__}"
            )
        raise NetworkError(f"request failed for {self.config.host}{path}")

    def get_json(self, path: str, params: Any = None) -> Any:
        return self.request_json("GET", path, params=params)

    def post_json(self, path: str, json_body: Any = None) -> Any:
        return self.request_json("POST", path, json_body=json_body)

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
                    if (
                        str(environment.get("environment") or "").lower()
                        == self.config.agent_environment.lower()
                    ):
                        project_id = str(environment.get("tracer_session_id") or "")
                        if project_id:
                            self._project_id = project_id
                            return project_id
            raise NotFoundError(
                f"LangSmith agent {self.config.agent_id!r} has no environment "
                f"{self.config.agent_environment!r}"
            )
        project_name = self.config.project.strip()
        canonical_name = canonical_uuid(project_name)
        if _UUID_RE.fullmatch(canonical_name):
            self._project_id = canonical_name
            return canonical_name
        project_id = find_project_id_by_name(self, project_name)
        if not project_id:
            raise NotFoundError(f"LangSmith project not found: {self.config.project!r}")
        self._project_id = project_id
        return project_id

    def fetch_trace_runs(self, trace_id: str, *, project_id: str | None = None) -> list[dict[str, Any]]:
        from console.tester.langsmith_export import backend

        self.warnings = []
        return backend.fetch_trace_runs(
            self, trace_id, project_id=project_id, warnings=self.warnings
        )


__all__ = [
    "ApiError",
    "AuthError",
    "ExportError",
    "LangSmithClient",
    "NetworkError",
    "NotFoundError",
]
