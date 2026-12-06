"""Backend interface of the observations-first Langfuse API."""

from __future__ import annotations

from typing import Any

from .client import LangfuseClient


class Backend:
    """Fetch one trace's observations and scores."""

    kind = "v4"
    api_version = "v4"

    def __init__(self, client: LangfuseClient) -> None:
        self.client = client
        self.warnings: list[str] = []

    def fetch_observations(
        self,
        trace_id: str,
        from_time: str | None = None,
        to_time: str | None = None,
        expand_metadata: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def fetch_scores(self, trace_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError
