"""Tests of the trace-backend selection factory."""

from __future__ import annotations

from infra.config import load_config
from infra.tracing import factory


def test_default_backend_is_langsmith_and_selects_its_exporter(tmp_path, monkeypatch) -> None:
    env = tmp_path / ".env"
    env.write_text("LANGSMITH_API_KEY=lsv2-test\n", encoding="utf-8")
    config = load_config(env_path=env)
    calls: list[str] = []

    monkeypatch.setattr(
        factory,
        "create_langsmith_exporter",
        lambda *args, **kwargs: calls.append("langsmith") or object(),
    )
    monkeypatch.setattr(
        factory,
        "create_langfuse_exporter",
        lambda *args, **kwargs: calls.append("langfuse") or object(),
    )

    assert factory.trace_backend(config) == "langsmith"
    assert factory.trace_export_active(config) is True
    assert factory.create_trace_exporter(config, factory.RunTraceMetadata(run_id="r", scenario="night")) is not None
    assert calls == ["langsmith"]


def test_langfuse_backend_stays_selectable(tmp_path, monkeypatch) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_TRACE_BACKEND=langfuse",
                "LANGFUSE_PUBLIC_KEY=pk-lf-test",
                "LANGFUSE_SECRET_KEY=sk-lf-test",
            ]
        ),
        encoding="utf-8",
    )
    config = load_config(env_path=env)
    calls: list[str] = []

    monkeypatch.setattr(
        factory,
        "create_langsmith_exporter",
        lambda *args, **kwargs: calls.append("langsmith") or object(),
    )
    monkeypatch.setattr(
        factory,
        "create_langfuse_exporter",
        lambda *args, **kwargs: calls.append("langfuse") or object(),
    )

    assert factory.trace_backend(config) == "langfuse"
    assert factory.trace_export_active(config) is True
    assert factory.create_trace_exporter(config, factory.RunTraceMetadata(run_id="r", scenario="night")) is not None
    assert calls == ["langfuse"]


def test_no_configured_backend_is_inactive(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    config = load_config(env_path=env)

    assert factory.trace_export_active(config) is False
    assert factory.create_trace_exporter(config, factory.RunTraceMetadata(run_id="r", scenario="night")) is None
