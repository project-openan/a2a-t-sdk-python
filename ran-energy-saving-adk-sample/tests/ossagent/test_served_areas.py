"""Tests of the served-area catalog and its fuzzy matching."""

from __future__ import annotations

from ossagent.business.served_areas import (
    RECOMMENDATION_THRESHOLD,
    SERVED_AREAS,
    build_area_options,
    build_area_proposal_text,
    match_served_areas,
    normalize_area,
    recommended_area,
    resolve_served_area,
    serves_area,
)


def test_every_served_area_is_resolved_by_its_names_and_aliases() -> None:
    for area in SERVED_AREAS:
        for name in area.names:
            assert resolve_served_area(name) == area


def test_normalization_removes_area_suffixes_and_case() -> None:
    assert normalize_area("  Region A  AREA ") == "a"
    assert normalize_area("区域 A") == "a"
    assert normalize_area("未知区域") == "未知"


def test_unknown_area_lists_every_served_area() -> None:
    matches = match_served_areas("Region Z")

    assert [match.area.area_id for match in matches] == ["region-a", "region-b"]
    assert recommended_area(matches) is None
    proposal = build_area_proposal_text("Region Z", matches, "en-US")
    assert "Region A" in proposal
    assert "Region B" in proposal
    assert "No close match" in proposal


def test_a_near_miss_is_recommended_but_still_needs_confirmation() -> None:
    matches = match_served_areas("Region A Admin Commitee")

    assert matches[0].area.area_id == "region-a"
    assert matches[0].score >= RECOMMENDATION_THRESHOLD
    assert recommended_area(matches) == matches[0].area
    proposal = build_area_proposal_text("Region A Admin Commitee", matches, "en-US")
    assert "Closest match: Region A" in proposal


def test_chinese_request_renders_the_localized_area_list() -> None:
    matches = match_served_areas("未知区域")
    proposal = build_area_proposal_text("未知区域", matches, "zh-CN")

    assert "区域 A" in proposal
    assert "区域 B" in proposal
    assert "未找到相近区域" in proposal


def test_options_payload_marks_the_recommended_area() -> None:
    matches = match_served_areas("区域 B 管委")
    payload = build_area_options("区域 B 管委", matches)
    options = payload["options"]

    assert payload["field"] == "region"
    assert payload["requested"] == "区域 B 管委"
    assert isinstance(options, list)
    selected = [option for option in options if option["recommended"]]
    assert len(selected) == 1
    assert selected[0]["labels"]["zh-CN"] == "区域 B"


def test_the_configured_region_is_served() -> None:
    """The deployment serves the region it is configured with, not only the demo catalog."""
    assert serves_area("A2ATestRegion") is False
    assert serves_area("A2ATestRegion", configured_region="A2ATestRegion") is True
    assert serves_area("a2atestregion", configured_region="A2ATestRegion") is True
    assert serves_area("A2ATestRegion9", configured_region="A2ATestRegion") is False


def test_the_demo_areas_stay_served_with_a_configured_region() -> None:
    assert serves_area("Region A", configured_region="A2ATestRegion") is True


def test_the_configured_region_is_offered_when_it_is_not_in_the_demo_catalog() -> None:
    """The deployment serves the configured region, so the client must be offered it."""
    matches = match_served_areas("A2ATestRegion3", configured_region="A2ATestRegion")

    assert matches[0].area.label("en-US") == "A2ATestRegion"
    assert recommended_area(matches) is matches[0].area
    proposal = build_area_proposal_text("A2ATestRegion3", matches, "en-US")
    assert "Served areas: A2ATestRegion; Region A; Region B." in proposal
    options = build_area_options("A2ATestRegion3", matches)["options"]
    assert options[0]["value"] == "A2ATestRegion"
    assert options[0]["recommended"] is True


def test_a_configured_region_that_is_a_demo_area_is_not_duplicated() -> None:
    matches = match_served_areas("Region Z", configured_region="Region A")

    labels = [match.area.label("en-US") for match in matches]
    assert labels.count("Region A") == 1
