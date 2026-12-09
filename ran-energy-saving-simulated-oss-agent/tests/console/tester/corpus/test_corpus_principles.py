"""Contract tests of the shared negotiation principles asset."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml
from ossagent.negotiation.domain.principles import NegotiationPrinciples, load_principles

CORPUS_DIR = Path(__file__).resolve().parents[4] / "console" / "tester" / "corpus"
PRINCIPLES_PATH = Path(__file__).resolve().parents[4] / "ossagent" / "negotiation" / "domain" / "principles.yaml"


def _write(tmp_path: Path, document: object) -> Path:
    path = tmp_path / "principles.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    return path


def _document(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "schema": "negotiation-principles/v1",
        "version": "2026-11-23.1",
        "principles": "Information: supply the requested items.\nFeasibility: accept the recommendation.",
    }
    document.update(overrides)
    return document


def test_the_committed_asset_loads() -> None:
    principles = load_principles()
    assert isinstance(principles, NegotiationPrinciples)
    assert principles.version
    assert principles.text.strip()
    assert principles.sha256 == hashlib.sha256(principles.text.encode("utf-8")).hexdigest()
    assert principles.version == "2026-12-09.1"


def test_a_named_feasibility_alternative_outranks_the_concession_ladder() -> None:
    """A concrete vendor alternative is accepted as-is; the ladder only chooses unanswered steps."""
    text = load_principles().text

    assert "When the request names a concrete alternative" in text
    assert "accept that alternative rather than" in text
    assert "Only when the vendor names no concrete alternative do you choose the step yourself" in text


def test_the_plan_less_objection_is_a_concession_rule() -> None:
    """A plan-less feasibility objection concedes; the reply grammar lives per protocol."""
    text = load_principles().text

    assert "Do not reject or abort while a concession step is still available." in text
    assert "until the ladder or the case-level client conditions leave no step" in text
    # Protocol grammar is not part of the shared business basis.
    assert "Standard-A2A terse confirmation" not in text
    assert "A2A-T has no counter performative" not in text


def test_an_absent_floor_is_not_a_reason_to_refuse() -> None:
    """The yellow-zone run read 'no floor' as 'no acceptable concession' and rejected."""
    text = load_principles().text

    assert "its absence is never a reason to refuse" in text
    assert "one step lowers the highest-rate segment" in text
    assert "the client chooses the dimension and the step" in text


def test_a_requested_version_must_match_the_file(tmp_path: Path) -> None:
    path = _write(tmp_path, _document())
    assert load_principles("2026-11-23.1", path=path).version == "2026-11-23.1"
    with pytest.raises(ValueError):
        load_principles("2026-11-24.1", path=path)


def test_an_empty_asset_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _document(principles="   "))
    with pytest.raises(ValueError):
        load_principles(path=path)


def test_an_unknown_schema_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _document(schema="negotiation-principles/v2"))
    with pytest.raises(ValueError):
        load_principles(path=path)


def test_a_missing_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_principles(path=tmp_path / "absent.yaml")
