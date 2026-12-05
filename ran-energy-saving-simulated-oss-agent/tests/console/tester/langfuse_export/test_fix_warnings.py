"""Warning semantics of the metrics-only Langfuse export."""

from __future__ import annotations

import pytest

from console.tester.langfuse_export.export import export_metrics
from console.tester.langfuse_export.normalize import detect_metadata_truncation

from fix_support import TRACE, FakeBackend, export_config, make_row, set_env, wire_export_backend


def run_export(monkeypatch, backend: FakeBackend) -> dict:
    wire_export_backend(monkeypatch, backend)
    return export_metrics(export_config(), TRACE)


# -- detection rules --------------------------------------------------------
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("y" * 197 + "...", True),   # 200 chars ending in the ellipsis marker
        ("y" * 200 + "...", True),   # 203 chars, documented alternative shape
        ("y" * 196 + "...", False),  # 199 chars: not a documented truncated length
        ("y" * 200, False),          # legitimate 200-char value, no ellipsis
        ("y" * 203, False),          # 203 chars but no ellipsis
        ("y" * 4214, False),         # real-world untruncated value
    ],
)
def test_metadata_truncation_detection_rules(value, expected):
    assert detect_metadata_truncation([{"metadata": {"note": value}}]) is expected


def test_metadata_truncation_detection_nested():
    row = {"metadata": {"outer": {"inner": ["y" * 197 + "..."]}}}
    assert detect_metadata_truncation([row]) is True


# -- warnings ---------------------------------------------------------------
def test_metadata_truncation_is_reported(monkeypatch):
    set_env(monkeypatch)
    rows = [make_row(metadata={"note": "y" * 197 + "..."})]

    result = run_export(monkeypatch, FakeBackend(rows=rows))

    assert any("metadata may be truncated" in warning for warning in result["warnings"])


def test_legit_200_char_metadata_does_not_warn(monkeypatch):
    set_env(monkeypatch)
    rows = [make_row(metadata={"note": "y" * 200})]

    result = run_export(monkeypatch, FakeBackend(rows=rows))

    assert not any("metadata" in warning for warning in result["warnings"])


def test_backend_warnings_are_extended_once(monkeypatch):
    set_env(monkeypatch)
    backend = FakeBackend(rows=[make_row()])
    backend.warnings.append("project lookup failed: ApiError")

    result = run_export(monkeypatch, backend)

    assert sum(1 for warning in result["warnings"] if "project lookup failed" in warning) == 1


def test_default_host_emits_warning(monkeypatch):
    set_env(monkeypatch, host=None)

    result = run_export(monkeypatch, FakeBackend(rows=[make_row()]))

    assert any("default EU host" in warning for warning in result["warnings"])


def test_api_public_suffix_is_normalised_with_warning(monkeypatch):
    set_env(monkeypatch, host="https://cloud.langfuse.com/api/public")

    result = run_export(monkeypatch, FakeBackend(rows=[make_row()]))

    assert any("host normalised" in warning for warning in result["warnings"])
