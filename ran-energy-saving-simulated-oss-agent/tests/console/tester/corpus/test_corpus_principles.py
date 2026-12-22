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
    assert principles.version == "2026-12-22.1"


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


def test_tied_highest_segments_step_down_together() -> None:
    """A 5/5 target lowers both segments to 2Mbps; lowering one leaves the rejected 5Mbps alive."""
    text = load_principles().text

    assert "every segment or site whose rate equals the current highest rate together" in text
    assert "leave a segment already below it unchanged" in text


def test_the_example_is_a_format_not_a_value_source() -> None:
    """The model cited the format example's 2Mbps/00:00-07:00 as if they were values (case 31)."""
    text = load_principles().text

    assert "shows the format only" in text
    assert "Never reuse them" in text


def test_a_missing_rate_offers_the_top_ladder_rung() -> None:
    """A request with no rate must not fall back to the example value."""
    text = load_principles().text

    assert "the ladder's top rung (10Mbps)" in text
    assert "for the outage window the request states" in text


def test_the_rate_moves_before_the_window() -> None:
    """One fixed 'not feasible' sentence produced three different dimensions across runs (case 32)."""
    text = load_principles().text

    assert "Move the rate first" in text
    assert "or when the vendor names a" in text
    assert "chooses which dimension" not in text


def test_a_rate_cap_applies_to_every_segment_above_it() -> None:
    """A multi-site proposal names one cap; it is not a bundle the client can partly reject."""
    text = load_principles().text

    assert "applies to every segment or site" in text
    assert "whose stated rate is above X" in text
    assert "not a bundle that can be partly rejected" in text


def test_a_choice_is_not_ambiguity() -> None:
    """`rate <= X or outage <= Y` is a choice, not a reason to reject."""
    text = load_principles().text

    assert "that is not ambiguity" in text
    assert "the rate before the window" in text


def test_a_rejection_is_the_last_resort() -> None:
    """A reject ends the negotiation; an offered value or a remaining step forbids it."""
    text = load_principles().text

    assert "A rejection ends this negotiation." in text
    assert "no concession step remains" in text
    assert "always" in text and "leaves one" in text


def test_the_target_value_carries_no_site_name() -> None:
    """`guaranteedThroughputTarget` is the segment list only; a live model prefixed a site."""
    text = load_principles().text

    assert "never a site or region name" in text


def test_the_principles_separate_the_type_from_the_situation() -> None:
    """The negotiation type is an A2A-T extension; standard A2A carries none."""
    text = load_principles().text

    assert "The negotiation type is an A2A-T extension." in text
    assert "A standard-A2A message carries no type" in text
    assert "name situations, not protocol fields" in text


def test_the_feasibility_summary_names_the_changed_site() -> None:
    """The case-29 body names LTE_RF_1039; a summary with only the rate leaves it unidentified."""
    text = load_principles().text

    assert "Name the site or segment whose value changes" in text
    assert "which part of the" in text


def test_the_concession_ladder_example_starts_above_ten_mbps() -> None:
    """A 15Mbps request must step to 10Mbps, not jump to the 5Mbps rung of a 10→5→2 example."""
    text = load_principles().text

    assert "15Mbps -> 10Mbps -> 5Mbps -> 2Mbps" in text
    # The example alone does not say where the ladder starts; the rule must name the rungs and
    # anchor them to the operator's rate, or a 15Mbps request reads 5Mbps as its first rung
    # (yellow-zone case 30).
    assert "The ladder rungs are" in text
    assert "10Mbps, 5Mbps and 2Mbps" in text
    assert "the rate the original request states is the starting point" in text
    assert "15Mbps request moves to 10Mbps, never" in text
    assert "Never skip a rung" in text


def test_an_overlap_is_corrected_not_rejected() -> None:
    """A correctable overlapping target is never a reason to reject (case 89)."""
    text = " ".join(load_principles().text.split())

    assert "The absence of a separately stated rate for the overlap" in text
    assert "is never a reason to reject" in text
    assert "keep that window and start the overlapping window at the earlier window's end" in text
    assert "list every segment of the corrected target" in text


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
