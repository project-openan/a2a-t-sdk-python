"""Contract tests of the shared run-detail page and its owner-agnostic API.

The page exists so a run id can be pasted into a ticket: the URL is the capability. These tests
pin the identity rules (no fallback to another run), the read-only owner bypass, and the degraded
run-level view of a run that no tester batch owns.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from infra.config import SampleConfig
from data_model.run_constants import PROTOCOL_A2A_T, PROTOCOL_PURE
from console.tester.snapshots import _locate_run_in_batch
from console.app import create_app

from tests.console.tester.test_tester_console import FakePromptClient, _PassRuntime


@pytest.fixture
async def client(
    offline_config: SampleConfig,
    tmp_path: Path,
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client bound to an app that advertises both request forms."""

    async def build(*args: object, **kwargs: object) -> _PassRuntime:
        del args, kwargs
        return _PassRuntime()

    factory: Callable[..., Any] = build
    app = create_app(
        offline_config,
        runs_dir=tmp_path,
        runtime_factory=factory,
        finished_grace_seconds=0.0,
        protocols=(PROTOCOL_A2A_T, PROTOCOL_PURE),
        ems_enabled=False,
        tester_prompt_client=FakePromptClient(),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


async def _finished_run(client: httpx.AsyncClient, *, owner: str | None = None) -> tuple[str, str]:
    """Run one full-flow case and return ``(batchId, runId)``."""
    headers = {"cookie": f"a2at_tester_client={owner}"} if owner else None
    created = await client.post(
        "/api/tester/batches",
        json={
            "caseIds": [1],
            "protocols": ["a2a-t"],
            "stopAfter": "final",
            "timeoutSeconds": 60,
        },
        headers=headers,
    )
    assert created.status_code == 201
    batch_id = str(created.json()["batchId"])
    await client.post(f"/api/tester/batches/{batch_id}/start", headers=headers)
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        payload = (
            await client.get(f"/api/tester/batches/{batch_id}", headers=headers)
        ).json()
        if payload.get("status") not in {"draft", "running"}:
            run_id = payload["items"][0].get("runId")
            assert run_id
            return batch_id, str(run_id)
        await asyncio.sleep(0.05)
    raise AssertionError(f"batch {batch_id} did not finish")


def test_the_tester_shell_carries_the_detail_controls() -> None:
    """The page route reuses the tester shell, so the shell owns the detail-mode controls."""
    page = (Path(__file__).resolve().parents[3] / "console" / "tester" / "static" / "index.html").read_text(
        encoding="utf-8"
    )
    assert 'id="detail-nav"' in page
    assert 'id="drawer-open-page"' in page


async def test_the_detail_page_injects_the_run_id(client: httpx.AsyncClient) -> None:
    response = await client.get("/runs/run-abc")

    assert response.status_code == 200
    assert '<meta name="a2at-detail-run" content="run-abc">' in response.text
    assert "/tester/main.js" in response.text


async def test_the_detail_endpoint_returns_the_tester_item(client: httpx.AsyncClient) -> None:
    batch_id, run_id = await _finished_run(client)

    response = await client.get(f"/api/runs/{run_id}/detail")

    assert response.status_code == 200
    payload = response.json()
    assert payload["found"] is True
    assert payload["runId"] == run_id
    assert payload["role"] == "modify"
    assert payload["batch"]["batchId"] == batch_id
    assert payload["caseId"] == 1
    assert payload["item"]["runId"] == run_id
    assert payload["item"]["status"] == "passed"


async def test_an_unknown_run_is_not_found_instead_of_falling_back(
    client: httpx.AsyncClient,
) -> None:
    await _finished_run(client)

    response = await client.get("/api/runs/run-missing/detail")

    assert response.status_code == 404
    assert response.json()["code"] == "run_not_found"


async def test_another_owner_can_read_the_detail_but_not_the_batch(
    client: httpx.AsyncClient,
) -> None:
    batch_id, run_id = await _finished_run(client, owner="owner-a")

    detail = await client.get(
        f"/api/runs/{run_id}/detail", headers={"cookie": "a2at_tester_client=owner-b"}
    )
    assert detail.status_code == 200

    batch = await client.get(
        f"/api/tester/batches/{batch_id}", headers={"cookie": "a2at_tester_client=owner-b"}
    )
    assert batch.status_code == 404


def test_the_run_resolver_covers_baseline_and_rerun_attempts() -> None:
    item = SimpleNamespace(
        run_id="run-modify",
        attempts=[{"runId": "run-attempt"}],
        baseline={"runId": "run-baseline"},
    )
    batch = SimpleNamespace(items=[item])

    assert _locate_run_in_batch(batch, "run-modify") == (0, "modify")
    assert _locate_run_in_batch(batch, "run-baseline") == (0, "baseline")
    assert _locate_run_in_batch(batch, "run-attempt") == (0, "attempt")
    assert _locate_run_in_batch(batch, "run-other") is None


async def test_a_run_without_a_tester_item_gets_a_run_level_view(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    run_dir = tmp_path / "run-wire-only"
    run_dir.mkdir()
    wire = {"ts": "2026-12-05T00:00:00Z", "direction": "out", "payload": {"seq": 1}}
    (run_dir / "wire.jsonl").write_text(json.dumps(wire) + "\n", encoding="utf-8")

    response = await client.get("/api/runs/run-wire-only/detail")

    assert response.status_code == 200
    payload = response.json()
    assert payload["found"] is True
    assert payload["role"] == "run"
    assert payload["item"] is None
    assert payload["wire"] is True
    assert payload["persisted"] is True
