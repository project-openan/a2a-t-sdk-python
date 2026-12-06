"""Tests of the parsed-corpus cache behind ``load_cases``."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

import console.tester.corpus.runner as runner


def _case_document(case_id: int, name: str) -> str:
    """Return the minimal YAML document the loader accepts."""
    return f"""
id: {case_id}
name: {name}
dimension: dimension-a
operation: Create
tags: [tag-a]
expect:
  protocols:
    a2a-t:
      negotiation:
        expected_rounds: 0
    a2a:
      negotiation:
        expected_rounds: 0
"""


def _write_case(cases_dir: Path, case_id: int, name: str) -> Path:
    path = cases_dir / f"case-{case_id}.yaml"
    path.write_text(_case_document(case_id, name), encoding="utf-8")
    return path


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every YAML document the loader parses during the test."""
    parsed: list[str] = []
    original: Callable[..., object] = runner.yaml.safe_load

    def counted(text: str, *args: object, **kwargs: object) -> object:
        parsed.append(text)
        return original(text, *args, **kwargs)

    monkeypatch.setattr(runner.yaml, "safe_load", counted)
    return parsed


def test_load_cases_parses_each_file_once_while_the_directory_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building a catalog is the dominant test cost; a second load must reuse the parse."""
    _write_case(tmp_path, 1, "Case one")
    _write_case(tmp_path, 2, "Case two")
    parsed = _count_parses(monkeypatch)

    first = runner.load_cases(tmp_path)
    second = runner.load_cases(tmp_path)

    assert [case["name"] for case in first] == ["Case one", "Case two"]
    assert [case["name"] for case in second] == ["Case one", "Case two"]
    assert len(parsed) == 2, "one parse per file, not one per load_cases call"


def test_load_cases_rereads_a_changed_file(tmp_path: Path) -> None:
    """The cache is keyed by name, mtime and size, so an edited case is never served stale."""
    path = _write_case(tmp_path, 1, "Case one")
    assert runner.load_cases(tmp_path)[0]["name"] == "Case one"

    path.write_text(_case_document(1, "Case renamed"), encoding="utf-8")

    assert runner.load_cases(tmp_path)[0]["name"] == "Case renamed"


def test_load_cases_returns_independent_documents(tmp_path: Path) -> None:
    """A caller mutating one document must not poison the cache for the next caller."""
    _write_case(tmp_path, 1, "Case one")

    first = runner.load_cases(tmp_path)
    first[0]["name"] = "poisoned"

    assert runner.load_cases(tmp_path)[0]["name"] == "Case one"


def test_load_cases_fresh_forces_a_parse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The catalog's explicit reload must re-read even when the signature is unchanged."""
    _write_case(tmp_path, 1, "Case one")
    runner.load_cases(tmp_path)
    parsed = _count_parses(monkeypatch)

    runner.load_cases(tmp_path)
    runner.load_cases(tmp_path, fresh=True)

    assert len(parsed) == 1
