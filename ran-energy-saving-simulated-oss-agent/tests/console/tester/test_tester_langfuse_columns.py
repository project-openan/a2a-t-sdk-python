"""Unit tests of the Langfuse cells appended to the tester arbitration sheet."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from console.tester.langfuse_export.config import Config
from console.tester.langsmith_export.config import LangSmithConfig
from data_model.run_constants import LANGUAGE_EN
from console.tester import langfuse_columns
from console.tester import routes as tester_routes
from console.tester.langfuse_columns import TRACE_COLUMN_COUNT, build_trace_columns
from console.tester.messages import TesterMessages

TRACE_ID = "0123456789abcdef0123456789abcdef"
RUN_ID = "run-1"


@pytest.fixture(autouse=True)
def _reset_rate_limit_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the process-wide 429 cooldown out of every test."""
    monkeypatch.setattr(langfuse_columns, "_cooldown_until", 0.0)


def _config() -> Config:
    return Config(host="http://langfuse", public_key="pk", secret_key="sk", host_source="env")


def _metrics() -> dict[str, Any]:
    return {
        "terminal": True,
        "tokens": {
            "input": 1261,
            "cachedInput": 630,
            "output": 2035,
            "total": 3296,
            "bySide": {
                "client": {"input": 100, "cachedInput": 20, "output": 50, "total": 150},
                "server": {"input": 1161, "cachedInput": 610, "output": 1985, "total": 3146},
            },
            "excludedClient": {"input": 40, "cachedInput": 10, "output": 20, "total": 60},
        },
        "negotiation": {
            "triggered": True,
            "rounds": 2,
            "latencyMs": 4200,
            "decisionAgentMs": 3500,
        },
        "latency": {"endToEndMs": 9000},
        "clientInterception": {"count": 1},
    }


def test_the_columns_map_the_metrics_document(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def fake_export(config: Config, trace_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"config": config, "trace_id": trace_id, **kwargs})
        return {"metrics": _metrics()}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_export)

    values, note = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path / "export"
    )

    assert note == ""
    assert values == [
        1261, 630, 2035, "是", 4200, 9000, 1,
        100, 20, 50, 1161, 610, 1985, 40, 10, 20, 3500,
    ]
    assert calls == [
        {
            "config": _config(),
            "trace_id": TRACE_ID,
            "run_id": RUN_ID,
            "expand_metadata": ["detail"],
        }
    ]


def test_missing_numbers_are_blank_not_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        langfuse_columns,
        "export_metrics",
        lambda *args, **kwargs: {
            "metrics": {
                "tokens": {},
                "negotiation": {"rounds": None, "latencyMs": None},
                "latency": {},
                "clientInterception": {},
            }
        },
    )
    values, note = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path
    )

    assert note == ""
    assert values == [
        0, 0, 0, "", "", "", 0,
        0, 0, 0, 0, 0, 0, 0, 0, 0, "",
    ]


def test_an_english_catalog_renders_yes_no_and_failure_notes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        langfuse_columns,
        "export_metrics",
        lambda *args, **kwargs: {"metrics": {"negotiation": {"rounds": 0}}},
    )
    messages = TesterMessages(LANGUAGE_EN)

    values, __ = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path, messages=messages
    )

    assert values[3] == "no"
    __, note = build_trace_columns(None, run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path, messages=messages)
    assert note.startswith("Trace metrics unavailable: ")


def test_an_untouched_run_reports_no_negotiation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        langfuse_columns,
        "export_metrics",
        lambda *args, **kwargs: {"metrics": {"negotiation": {"rounds": 0}}},
    )
    values, __ = build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path)
    assert values[3] == "否"
    assert values[6] == 0


def test_no_config_skips_the_fetch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("must not fetch without credentials")

    monkeypatch.setattr(langfuse_columns, "export_metrics", fail)
    values, note = build_trace_columns(None, run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path)
    assert values == [""] * TRACE_COLUMN_COUNT
    assert note == "Trace 指标未取到：未配置 Trace 导出凭据"


def test_a_missing_or_malformed_trace_id_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("must not fetch an invalid trace id")

    monkeypatch.setattr(langfuse_columns, "export_metrics", fail)
    _values, missing = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id="", out_root=tmp_path
    )
    _values, malformed = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id="not-a-trace", out_root=tmp_path
    )
    assert missing == "Trace 指标未取到：缺少 trace id"
    assert malformed == "Trace 指标未取到：trace id 格式无效"


def test_an_export_exception_leaves_blank_cells(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(langfuse_columns, "export_metrics", fail)
    values, note = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path
    )
    assert values == [""] * TRACE_COLUMN_COUNT
    assert note == "Trace 指标未取到：RuntimeError: boom"


def test_an_empty_export_reports_its_warnings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        langfuse_columns,
        "export_metrics",
        lambda *args, **kwargs: {"metrics": None, "warnings": ["trace not found"]},
    )
    values, note = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path
    )
    assert values == [""] * TRACE_COLUMN_COUNT
    assert note == "Trace 指标未取到：trace not found"


def test_each_run_is_fetched_once_per_batch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, str, Path]] = []

    def fake(config: Config | None, run_id: str, trace_id: str, out_root: Path) -> tuple[list[object], str]:
        calls.append((run_id, trace_id, out_root))
        return [1] * TRACE_COLUMN_COUNT, ""

    monkeypatch.setattr(tester_routes, "_trace_columns_with_timeout", fake)
    snapshot = {
        "items": [
            {"runId": "run-1", "langfuseTraceId": TRACE_ID, "round": 1},
            {"runId": "run-1", "langfuseTraceId": TRACE_ID, "round": 2},
            {"runId": "run-2", "langfuseTraceId": ""},
            {},
        ]
    }

    columns = tester_routes._trace_columns(snapshot, _config(), tmp_path)

    assert set(columns) == {"run-1", "run-2"}
    assert sorted(calls) == [
        ("run-1", TRACE_ID, tmp_path / "run-1" / "langfuse-export"),
        ("run-2", "", tmp_path / "run-2" / "langfuse-export"),
    ]


def test_a_missing_runs_dir_becomes_a_note_not_a_crash(tmp_path: Path) -> None:
    snapshot = {"items": [{"runId": "run-1", "langfuseTraceId": TRACE_ID}]}

    columns = tester_routes._trace_columns(snapshot, _config(), None)

    assert columns == {
        "run-1": (
            [""] * TRACE_COLUMN_COUNT,
            "Trace 指标未取到：导出时未提供 run 目录",
        )
    }


def test_a_settled_cache_serves_the_cells_without_a_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []

    def fake_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"metrics": _metrics()}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_export)
    out_root = tmp_path / "run-1" / "langfuse-export"

    first = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root, settled=True
    )
    second = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root
    )

    assert first == second == (
        [1261, 630, 2035, "是", 4200, 9000, 1, 100, 20, 50, 1161, 610, 1985, 40, 10, 20, 3500],
        "",
    )
    assert len(calls) == 1


def test_a_non_terminal_fetch_is_cached_unsettled_and_refetched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []

    def fake_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        metrics = _metrics()
        metrics["terminal"] = False
        return {"metrics": metrics}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_export)
    out_root = tmp_path / "run-1" / "langfuse-export"

    build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)
    build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)

    assert len(calls) == 2


def test_a_cache_without_the_current_version_is_refetched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []

    def fake_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"metrics": _metrics()}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_export)
    out_root = tmp_path / "run-1" / "langfuse-export"
    out_root.mkdir(parents=True)
    (out_root / "metrics.json").write_text(
        json.dumps(
            {
                "traceId": TRACE_ID,
                "runId": RUN_ID,
                "settled": True,
                "metrics": _metrics(),
            }
        ),
        encoding="utf-8",
    )

    build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)

    assert len(calls) == 1


def test_a_version_2_cache_is_refetched_after_the_token_semantics_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []

    def fake_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"metrics": _metrics()}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_export)
    out_root = tmp_path / "run-1" / "langfuse-export"
    out_root.mkdir(parents=True)
    (out_root / "metrics.json").write_text(
        json.dumps(
            {
                "cacheVersion": 2,
                "traceId": TRACE_ID,
                "runId": RUN_ID,
                "settled": True,
                "metrics": _metrics(),
            }
        ),
        encoding="utf-8",
    )

    build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)

    assert len(calls) == 1


def test_a_version_3_cache_is_refetched_after_the_latency_semantics_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []

    def fake_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"metrics": _metrics()}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_export)
    out_root = tmp_path / "run-1" / "langfuse-export"
    out_root.mkdir(parents=True)
    (out_root / "metrics.json").write_text(
        json.dumps(
            {
                "cacheVersion": 3,
                "traceId": TRACE_ID,
                "runId": RUN_ID,
                "settled": True,
                "metrics": _metrics(),
            }
        ),
        encoding="utf-8",
    )

    build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)

    assert len(calls) == 1


def test_a_version_4_cache_without_a_backend_is_refetched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []

    def fake_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"metrics": _metrics()}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_export)
    out_root = tmp_path / "run-1" / "langfuse-export"
    out_root.mkdir(parents=True)
    (out_root / "metrics.json").write_text(
        json.dumps(
            {
                "cacheVersion": 4,
                "traceId": TRACE_ID,
                "runId": RUN_ID,
                "settled": True,
                "metrics": _metrics(),
            }
        ),
        encoding="utf-8",
    )

    build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)

    assert len(calls) == 1


def _langsmith_config() -> LangSmithConfig:
    return LangSmithConfig(
        host="http://langsmith",
        api_key="lsv2-test",
        project_id="project-1",
    )


def test_a_langfuse_cache_is_not_served_for_langsmith(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    langfuse_calls: list[object] = []
    langsmith_calls: list[object] = []

    def fake_langfuse(*args: Any, **kwargs: Any) -> dict[str, Any]:
        langfuse_calls.append((args, kwargs))
        return {"metrics": _metrics()}

    def fake_langsmith(*args: Any, **kwargs: Any) -> dict[str, Any]:
        langsmith_calls.append((args, kwargs))
        return {"metrics": _metrics()}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_langfuse)
    monkeypatch.setattr(langfuse_columns, "export_langsmith_metrics", fake_langsmith)
    out_root = tmp_path / "run-1" / "langfuse-export"

    build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)
    cells, note = build_trace_columns(
        _langsmith_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root
    )

    assert len(langfuse_calls) == 1
    assert len(langsmith_calls) == 1
    assert note == ""
    assert len(cells) == TRACE_COLUMN_COUNT
    document = json.loads((out_root / "metrics.json").read_text(encoding="utf-8"))
    assert document["backend"] == "langsmith"


def test_a_langsmith_cache_is_not_served_for_langfuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        langfuse_columns,
        "export_metrics",
        lambda *args, **kwargs: (calls.append("langfuse"), {"metrics": _metrics()})[1],
    )
    monkeypatch.setattr(
        langfuse_columns,
        "export_langsmith_metrics",
        lambda *args, **kwargs: (calls.append("langsmith"), {"metrics": _metrics()})[1],
    )
    out_root = tmp_path / "run-1" / "langfuse-export"

    build_trace_columns(_langsmith_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)
    build_trace_columns(_config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root)

    assert calls == ["langsmith", "langfuse"]


def test_an_unsettled_cache_is_refetched_and_upgraded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []

    def fake_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        metrics = _metrics()
        metrics["tokens"] = {"input": len(calls), "output": 1, "total": len(calls) + 1}
        return {"metrics": metrics}

    monkeypatch.setattr(langfuse_columns, "export_metrics", fake_export)
    out_root = tmp_path / "run-1" / "langfuse-export"

    early, _ = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root, settled=False
    )
    refreshed, note = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root
    )
    cached, _ = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=out_root
    )

    assert early[0] == 1
    assert refreshed[0] == 2
    assert note == ""
    assert cached == refreshed
    assert len(calls) == 2


def test_a_429_starts_a_shared_cooldown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []

    def rate_limited(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        raise RuntimeError("HTTP 429 Too Many Requests")

    monkeypatch.setattr(langfuse_columns, "export_metrics", rate_limited)

    _values, note = build_trace_columns(
        _config(), run_id=RUN_ID, trace_id=TRACE_ID, out_root=tmp_path / "a"
    )
    assert "429" in note
    other_trace = "fedcba9876543210fedcba9876543210"
    values, cooled = build_trace_columns(
        _config(), run_id="run-2", trace_id=other_trace, out_root=tmp_path / "b"
    )

    assert values == [""] * TRACE_COLUMN_COUNT
    assert "冷却中" in cooled
    assert len(calls) == 1


def test_a_slow_trace_times_out_without_failing_the_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def slow(*args: Any, **kwargs: Any) -> tuple[list[object], str]:
        time.sleep(0.2)
        return [1] * TRACE_COLUMN_COUNT, ""

    monkeypatch.setattr(tester_routes, "TRACE_FETCH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(tester_routes, "build_trace_columns", slow)

    values, note = tester_routes._trace_columns_with_timeout(
        _config(), RUN_ID, TRACE_ID, tmp_path
    )

    assert values == [""] * TRACE_COLUMN_COUNT
    assert "秒内未完成" in note
