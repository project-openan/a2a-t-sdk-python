"""Configuration of the LangSmith read-back used by the tester report."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_LANGSMITH_ENDPOINT = "https://api.smith.langchain.com"


class LangSmithConfigError(ValueError):
    """Raised when the LangSmith read-back cannot be configured."""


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
        self.host = (self.host or DEFAULT_LANGSMITH_ENDPOINT).strip().rstrip("/")
        self.api_key = (self.api_key or "").strip()
        if not self.api_key:
            raise LangSmithConfigError("missing LangSmith API key (LANGSMITH_API_KEY)")
        for suffix in ("/otel/v1/traces", "/otel"):
            if self.host.endswith(suffix):
                self.host = self.host[: -len(suffix)].rstrip("/")
                break

    @property
    def uses_agent_addressing(self) -> bool:
        """Return whether the destination is addressed by agent id and environment."""
        return bool(self.agent_id and self.agent_environment)

    def headers(self) -> dict[str, str]:
        """Return the authenticated API headers of this destination."""
        headers = {
            "x-api-key": self.api_key,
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
