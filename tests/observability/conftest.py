"""Shared pytest fixtures: OTel global isolation for per-test providers.

The opentelemetry-api set_tracer_provider / set_meter_provider are once-per-process;
per-test fixtures that create fresh providers must reset these globals first.
The SDK-installed provider registry (setup._INSTALLED_PROVIDERS, spec E3) gets the
same treatment: stale providers from one test must never be flushed/shut down by
a later one.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterator

import pytest


def _reset_once(lock: object) -> None:
    if lock is None:
        return
    for attr in ("_set", "_done"):
        if hasattr(lock, attr):
            setattr(lock, attr, False)  # type: ignore[attr-defined]


def _clear_installed_providers() -> None:
    setup_module = importlib.import_module("a2a_t.observability.setup")
    setup_module._INSTALLED_PROVIDERS.clear()


@pytest.fixture(autouse=True)
def _reset_otel_globals() -> Iterator[None]:
    import opentelemetry.metrics._internal as metrics_internal
    import opentelemetry.trace as trace_api

    trace_api._TRACER_PROVIDER = None  # type: ignore[assignment]
    # The meter globals live on the private _internal module; the public
    # opentelemetry.metrics package does not re-export them.
    metrics_internal._METER_PROVIDER = None  # type: ignore[assignment]
    _reset_once(getattr(trace_api, "_TRACER_PROVIDER_SET_ONCE", None))
    _reset_once(getattr(metrics_internal, "_METER_PROVIDER_SET_ONCE", None))
    _clear_installed_providers()
    yield
    _clear_installed_providers()
