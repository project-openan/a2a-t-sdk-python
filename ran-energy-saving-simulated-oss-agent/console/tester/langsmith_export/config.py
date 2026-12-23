"""Configuration of the LangSmith read-back used by the tester report."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

DEFAULT_LANGSMITH_ENDPOINT = "https://api.smith.langchain.com"

_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ENDPOINT_SUFFIXES = ("/otel/v1/traces", "/otel", "/api/v1", "/api/v2")


class LangSmithConfigError(ValueError):
    """Raised when the LangSmith read-back cannot be configured."""


def canonical_uuid(value: str) -> str:
    """Return a 32-hex id as a hyphenated UUID; other values are returned stripped."""
    text = (value or "").strip()
    if _HEX32_RE.fullmatch(text):
        return f"{text[0:8]}-{text[8:12]}-{text[12:16]}-{text[16:20]}-{text[20:32]}"
    return text


def is_uuid(value: str) -> bool:
    """Return whether a value is a UUID (hyphenated or 32-hex)."""
    return bool(_UUID_RE.fullmatch(canonical_uuid(value)))


def normalise_endpoint(value: str) -> str:
    """Strip trailing slashes and OTLP/API path suffixes from a configured endpoint."""
    host = (value or DEFAULT_LANGSMITH_ENDPOINT).strip().rstrip("/")
    changed = True
    while changed:
        changed = False
        lowered = host.lower()
        for suffix in _ENDPOINT_SUFFIXES:
            if lowered.endswith(suffix):
                host = host[: -len(suffix)].rstrip("/")
                changed = True
                break
    return host


@dataclass
class LangSmithConfig:
    """Endpoint, credentials and destination of the tester's LangSmith read-back."""

    host: str
    api_key: str
    workspace_id: str = ""
    agent_id: str = ""
    agent_environment: str = ""
    project: str = "default"
    project_id: str = ""
    proxy: str | None = None
    no_proxy: bool = False
    cacert: str | None = None
    insecure: bool = False
    connect_timeout: float = 5.0
    read_timeout: float = 30.0
    max_attempts: int = 3

    def __post_init__(self) -> None:
        self.host = normalise_endpoint(self.host)
        self.api_key = (self.api_key or "").strip()
        if not self.api_key:
            raise LangSmithConfigError("missing LangSmith API key (LANGSMITH_API_KEY)")
        self.project_id = canonical_uuid(self.project_id)

    @property
    def uses_agent_addressing(self) -> bool:
        """Return whether the destination is addressed by agent id and environment."""
        return bool(self.agent_id and self.agent_environment)

    def headers(self) -> dict[str, str]:
        """Return the authenticated API headers of this destination."""
        headers = {
            "X-Api-Key": self.api_key,
            "Accept": "application/json",
            "User-Agent": "langsmith-export/1.0",
        }
        if self.workspace_id:
            headers["X-Tenant-Id"] = self.workspace_id
        return headers


def load_langsmith_config(config: Any) -> LangSmithConfig:
    """Build the read-back config from a :class:`infra.config.SampleConfig`."""
    return LangSmithConfig(
        host=str(getattr(config, "langsmith_endpoint", "") or DEFAULT_LANGSMITH_ENDPOINT),
        api_key=str(getattr(config, "langsmith_api_key", "") or ""),
        workspace_id=str(getattr(config, "langsmith_workspace_id", "") or ""),
        agent_id=str(getattr(config, "langsmith_agent_id", "") or ""),
        agent_environment=str(getattr(config, "langsmith_agent_environment", "") or ""),
        project=str(getattr(config, "langsmith_project", "") or "default"),
        project_id=str(getattr(config, "langsmith_project_id", "") or ""),
        cacert=str(getattr(config, "ca_bundle", "") or "") or None,
    )
