"""Tests of the RAN Agent server's ``both``-mode SDK handler wrapper."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from a2a.server.request_handlers import DefaultRequestHandler
from a2a_t.observability import A2ATObservabilityConfig, A2ATRequestHandlerDecorator
from testing.mock_ran_agent.server_app import build_agent_card, build_rest_app


def _executor() -> Any:
    """Minimal executor stand-in: the app assembly never calls it."""
    return SimpleNamespace(execute=None, cancel=None)


def test_the_plain_handler_is_kept_without_an_observability_config() -> None:
    app = build_rest_app(agent_card=build_agent_card(host="127.0.0.1", port=8000), executor=_executor())

    assert isinstance(app.state.request_handler, DefaultRequestHandler)


def test_both_mode_wraps_the_ran_agent_handler_with_the_sdk_decorator() -> None:
    app = build_rest_app(
        agent_card=build_agent_card(host="127.0.0.1", port=8000),
        executor=_executor(),
        observability_config=A2ATObservabilityConfig(
            endpoint="http://127.0.0.1:4318",
            protocol="http/protobuf",
        ),
    )

    assert isinstance(app.state.request_handler, A2ATRequestHandlerDecorator)
