# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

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
