"""Retry exhaustion on 429/5xx must be a network failure.

Covers ``NetworkError`` with the final HTTP status in the message, both at the
client level and through ``export_metrics``, plus the guarantee that non-retryable
4xx still map to ``ApiError``.
"""

from __future__ import annotations

import pytest

from console.tester.langfuse_export.client import NetworkError

from fix_support import TRACE, FakeResponse, export_config, make_client, set_env

RETRYABLE = [429, 500, 502, 503, 504]


@pytest.mark.parametrize("status", RETRYABLE)
def test_retry_exhausted_raises_network_error_with_last_status(monkeypatch, status):
    client = make_client(monkeypatch)
    attempts: list[str] = []

    def router(url, params=None, timeout=None):
        attempts.append(url)
        return FakeResponse(status)

    monkeypatch.setattr(client.session, "get", router)
    with pytest.raises(NetworkError) as info:
        client.get_json("/api/public/health")

    assert str(status) in str(info.value)
    assert "retry exhausted" in str(info.value)
    assert len(attempts) == 3  # max_attempts: 1 initial + 2 retries
    assert client.records[-1].endpoint == "/api/public/health"
    assert client.records[-1].status == status


def test_retry_exhausted_does_not_raise_api_error(monkeypatch):
    from console.tester.langfuse_export.client import ApiError

    client = make_client(monkeypatch)
    monkeypatch.setattr(client.session, "get", lambda *a, **k: FakeResponse(503))
    with pytest.raises(NetworkError):
        client.get_json("/api/public/v2/observations")
    # A retryable status is transport-level: it must not fall through to ApiError.
    assert not isinstance(NetworkError("x"), ApiError)


@pytest.mark.parametrize("status", [429, 500])
def test_export_metrics_propagates_retry_exhaustion(monkeypatch, status):
    from console.tester.langfuse_export import export

    set_env(monkeypatch)
    client = make_client(monkeypatch)
    monkeypatch.setattr(client.session, "get", lambda url, params=None, timeout=None: FakeResponse(status))
    monkeypatch.setattr(export, "_client_from", lambda config: client)

    with pytest.raises(NetworkError) as info:
        export.export_metrics(export_config(), TRACE)

    assert str(status) in str(info.value)
    assert "retry exhausted" in str(info.value)


def test_export_metrics_raises_api_error_for_non_retryable_400(monkeypatch):
    from console.tester.langfuse_export import export
    from console.tester.langfuse_export.client import ApiError

    set_env(monkeypatch)
    client = make_client(monkeypatch)
    monkeypatch.setattr(client.session, "get", lambda url, params=None, timeout=None: FakeResponse(400))
    monkeypatch.setattr(export, "_client_from", lambda config: client)

    with pytest.raises(ApiError) as info:
        export.export_metrics(export_config(), TRACE)

    assert "400" in str(info.value)
