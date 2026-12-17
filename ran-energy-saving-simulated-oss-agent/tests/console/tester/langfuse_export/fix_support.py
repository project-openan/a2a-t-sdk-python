"""Shared fakes and helpers for the langfuse_export tests.

This module is deliberately not named ``test_*`` so pytest does not collect it.
It is imported by the ``test_*.py`` files via the ``tests/langfuse_export`` entry
that ``conftest.py`` puts on ``sys.path``.
"""

from __future__ import annotations

import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from console.tester.langfuse_export import client as client_module
from console.tester.langfuse_export.client import LangfuseClient

TRACE = "9f2c1a7de4b34c0e8a5f2d1c6b9e3a70"


@contextmanager
def workdir(name: str):
    """Create ``<unique-root>/<name>`` and remove the root afterwards.

    ``tmp_path`` is unusable here (the sandbox denies ``%TEMP%``), and pytest-xdist runs files
    on several workers, so a fixed path would let one worker delete another's directory. The
    requested name stays the leaf so callers may still use ``cwd.parent`` safely.
    """
    root = Path(tempfile.mkdtemp(prefix="tmp_test_fix_", dir="."))
    path = root / name
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(root, ignore_errors=True)


# -- raw rows ---------------------------------------------------------------
def make_row(**overrides: Any) -> dict[str, Any]:
    """Synthetic observation row with the fields ``normalize`` consumes."""
    base: dict[str, Any] = {
        "id": "obs_1",
        "traceId": TRACE,
        "parentObservationId": None,
        "type": "SPAN",
        "name": "root",
        "startTime": "2026-11-06T22:14:02.100Z",
        "endTime": "2026-11-06T22:14:02.110Z",
        "latency": 0.01,
        "level": "DEFAULT",
        "usageDetails": {},
        "metadata": {},
    }
    base.update(overrides)
    return base


# -- fake HTTP --------------------------------------------------------------
class FakeResponse:
    """Minimal ``requests.Response`` stand-in (json / status / headers)."""

    def __init__(
        self,
        status: int = 200,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status
        self._payload = {} if payload is None else payload
        self.headers = dict(headers or {})
        self.text = text

    def json(self) -> Any:
        return self._payload

    def close(self) -> None:
        pass

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


def make_client(monkeypatch, host: str = "https://example.test") -> LangfuseClient:
    """Real client with retry sleeps disabled; no request ever leaves the process."""
    monkeypatch.setattr(client_module.time, "sleep", lambda *_: None)
    return LangfuseClient(host, "pk-test", "sk-test", max_attempts=3)


def install_session_router(monkeypatch, client: LangfuseClient, router) -> list[tuple[str, dict[str, Any]]]:
    """Patch ``client.session.get`` with ``router(url, params)`` and record calls."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_get(url: str, params: Any = None, timeout: Any = None):
        calls.append((url, dict(params or {})))
        return router(url, params)

    monkeypatch.setattr(client.session, "get", fake_get)
    return calls


# -- fake backend -----------------------------------------------------------
class FakeBackend:
    """Backend stand-in implementing the observations-first interface."""

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        scores: list[dict[str, Any]] | None = None,
        truncated: bool = False,
        kind: str = "v4",
        api_version: str = "v4",
    ) -> None:
        self.kind = kind
        self.api_version = api_version
        self.rows = rows or []
        self.scores = scores or []
        self.truncated = truncated
        self.warnings: list[str] = []
        self.observation_args: list[tuple] = []

    def fetch_observations(self, trace_id, from_time=None, to_time=None, expand_metadata=None):
        self.observation_args.append((trace_id, from_time, to_time, expand_metadata))
        return self.rows

    def fetch_scores(self, trace_id):
        return self.scores


def wire_export_backend(monkeypatch, backend: FakeBackend) -> None:
    """Make ``export_metrics`` use ``backend`` instead of the HTTP client."""
    from console.tester.langfuse_export import export

    monkeypatch.setattr(export, "_client_from", lambda config: FakeApiClient())
    monkeypatch.setattr(export, "V4Backend", lambda client: backend)


class FakeApiClient:
    """``LangfuseClient`` stand-in for backend unit tests (records calls, no HTTP)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.records: list[Any] = []
        self.page_bodies: dict[str, list[dict[str, Any]]] = {}
        self.cursor_bodies: dict[str, list[dict[str, Any]]] = {}
        self.on_get = None

    def get_json(self, path: str, params: dict[str, Any] | None = None):
        params = dict(params or {})
        self.calls.append((path, params))
        if self.on_get is not None:
            return self.on_get(path, params)
        queue = self.page_bodies.get(path)
        if queue:
            return queue.pop(0)
        return {"data": [], "meta": {}}

    def iter_cursor_pages(self, path, params, max_pages, cursor_key="cursor"):
        self.calls.append((path, dict(params or {})))
        queue = self.cursor_bodies.get(path, [])
        for _ in range(max_pages):
            if not queue:
                return
            body = queue.pop(0)
            yield body
            if not (body.get("meta") or {}).get(cursor_key):
                return

    def close(self) -> None:
        pass


# -- misc -------------------------------------------------------------------
def set_env(monkeypatch, host: str | None = "https://cloud.langfuse.com") -> None:
    """Provide offline credentials; ``host=None`` exercises the default-host path."""
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    if host is None:
        monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    else:
        monkeypatch.setenv("LANGFUSE_HOST", host)


def export_config():
    """Load a Config from the credentials ``set_env`` installed."""
    from console.tester.langfuse_export.config import load_config

    return load_config()
