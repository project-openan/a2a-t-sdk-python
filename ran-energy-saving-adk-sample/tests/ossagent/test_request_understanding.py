"""Tests of request understanding: an LLM reading that never rewrites the operator's text."""

from __future__ import annotations

from typing import Any, cast

import pytest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from ossagent.understanding import BusinessIntent
from ossagent.understanding.intent import INTENT_SOURCE_MODEL, INTENT_SOURCE_RAW, OperatorRequest, ProcessedIntent
from ossagent.understanding.processor import (
    AdkIntentReader,
    DemoIntentProcessor,
    IntentExtractionError,
    _processed_intent,
    apply_region_profile_text,
)
from ossagent.understanding.reader import build_request_reader

from tests.support.adk_fake_model import FixedResponseModel, build_fake_model

_TEXT = "Start energy saving in Region A with 00:00–17:30 at 10 Mbps."


class _FakeExtractor:
    """Intent extractor double returning one fixed business reading."""

    def __init__(self, intent: BusinessIntent | None = None, error: Exception | None = None) -> None:
        self.intent = intent
        self.error = error
        self.texts: list[str] = []

    async def extract(self, request: OperatorRequest) -> ProcessedIntent:
        self.texts.append(request.text)
        if self.error is not None:
            raise self.error
        assert self.intent is not None
        return _processed_intent(request.text, self.intent)


async def test_without_a_model_the_request_stays_raw() -> None:
    processor = DemoIntentProcessor(language="en-US")

    intent = await processor.process(OperatorRequest(text=_TEXT, language="en-US"))

    assert intent.source == INTENT_SOURCE_RAW
    assert intent.raw_request == _TEXT
    assert intent.normalized_text == _TEXT
    assert intent.plain_text == _TEXT
    assert intent.warnings


async def test_the_parsed_intent_keeps_the_operator_text_verbatim() -> None:
    extractor = _FakeExtractor(
        BusinessIntent(
            operation_type="Create",
            region="Region A",
            windows=["{00:00~17:30,10Mbps}"],
            energy_saving_goal="Maximize energy saving.",
        )
    )
    processor = DemoIntentProcessor(language="en-US", extractor=extractor)

    intent = await processor.process(OperatorRequest(text=_TEXT, language="en-US"))

    assert extractor.texts == [_TEXT]
    assert intent.source == INTENT_SOURCE_MODEL
    assert intent.region == "Region A"
    assert intent.windows == ("{00:00~17:30,10Mbps}",)
    # The intent is a reading, not a rewrite: every text surface is the operator's own text.
    assert intent.raw_request == _TEXT
    assert intent.normalized_text == _TEXT
    assert intent.plain_text == _TEXT


async def test_an_extraction_failure_falls_back_to_the_raw_text() -> None:
    extractor = _FakeExtractor(error=IntentExtractionError("no parseable intent"))
    processor = DemoIntentProcessor(language="en-US", extractor=extractor)

    intent = await processor.process(OperatorRequest(text=_TEXT, language="en-US"))

    assert intent.source == INTENT_SOURCE_RAW
    assert intent.normalized_text == _TEXT
    assert any("no parseable intent" in warning for warning in intent.warnings)


def test_processed_intent_maps_every_business_field() -> None:
    intent = _processed_intent(
        _TEXT,
        BusinessIntent(
            operation_type="Modify",
            region="Region A",
            sites=["Site 1", "Site 2"],
            windows=["{00:00~03:00,10Mbps}", "{03:00~05:00,2Mbps}"],
            energy_saving_goal="Maximize energy saving.",
            task_description="Update the running task.",
            expected_output="Intent report.",
            background_event="planned outage 03:00~05:00",
            missing_fields=["siteList"],
            conflicts=["overlapping windows"],
        ),
    )

    assert intent.operation_type == "Modify"
    assert intent.sites == ("Site 1", "Site 2")
    assert intent.windows == ("{00:00~03:00,10Mbps}", "{03:00~05:00,2Mbps}")
    assert intent.background_event == "planned outage 03:00~05:00"
    assert intent.missing_fields == ("siteList",)
    assert intent.conflicts == ("overlapping windows",)


@pytest.mark.parametrize(
    ("language", "expected_region", "expected_sites"),
    [
        ("en-US", "A2ATestRegion", ("NES_27A_321071", "LNR_KPI_7745")),
        ("zh-CN", "A2ATestRegion", ("NES_27A_321071", "LNR_KPI_7745")),
    ],
)
def test_the_vendor_profile_rewrites_the_example_request_once(
    language: str,
    expected_region: str,
    expected_sites: tuple[str, ...],
) -> None:
    from ossagent.business.scenario import EXAMPLE_REQUESTS, SCENARIO_FEASIBILITY

    neutral = EXAMPLE_REQUESTS[SCENARIO_FEASIBILITY][language]
    old_region = "Region A" if language == "en-US" else "区域 A"
    old_sites = ("NRES_XCS_6102937", "LTE_26441_LNR_OCL")

    profiled = apply_region_profile_text(
        neutral,
        old_region=old_region,
        region=expected_region,
        old_sites=old_sites,
        sites=expected_sites,
        language=language,
    )

    assert expected_region in profiled
    for old in (old_region, *old_sites):
        assert old not in profiled


async def test_the_intent_reader_ignores_a_thought_part() -> None:
    """Reasoning text is not the model's declared reading of the request."""
    content = types.Content(
        role="model",
        parts=[
            types.Part(
                text='{"operation_type": "Modify", "region": "Region Thought"}',
                thought=True,
            ),
            types.Part(
                text=(
                    '{"operation_type": "Create", "region": "Region A",'
                    ' "task_description": "Start the energy-saving task."}'
                )
            ),
        ],
    )
    reader = AdkIntentReader(
        build_request_reader(FixedResponseModel(response=LlmResponse(content=content)))
    )

    intent = await reader.extract(OperatorRequest(text=_TEXT, language="en-US"))

    assert intent.operation_type == "Create"
    assert intent.region == "Region A"


async def test_one_intent_turn_bounds_the_model_calls() -> None:
    """The intent step is one answer with no correction turn: two calls is the whole budget."""
    content = types.Content(
        role="model",
        parts=[types.Part(text='{"operation_type": "Create", "region": "Region A"}')],
    )
    reader = AdkIntentReader(
        build_request_reader(FixedResponseModel(response=LlmResponse(content=content)))
    )
    recorded: list[Any] = []
    original = reader._runner

    class _Recorder:
        def run_async(self, **kwargs: Any) -> Any:
            recorded.append(kwargs.get("run_config"))
            return original.run_async(**kwargs)

    reader._runner = cast(Any, _Recorder())

    try:
        await reader.extract(OperatorRequest(text=_TEXT, language="en-US"))
    finally:
        reader._runner = original

    assert recorded
    assert {config.max_llm_calls for config in recorded} == {2}


async def test_the_intent_reader_names_the_model_error_code() -> None:
    """An ADK error carrier must surface its code instead of a generic 'no intent'."""
    model = FixedResponseModel(
        response=LlmResponse(
            content=None,
            error_code="MODEL_RETURNED_NO_CONTENT",
            error_message="the model returned no content",
        )
    )
    reader = AdkIntentReader(build_request_reader(model))

    with pytest.raises(IntentExtractionError, match="MODEL_RETURNED_NO_CONTENT"):
        await reader.extract(OperatorRequest(text=_TEXT, language="en-US"))


def test_the_request_reader_declares_the_business_intent_schema() -> None:
    """The response contract must not silently disappear from the agent definition."""
    agent = build_request_reader(build_fake_model())

    assert agent.output_schema is BusinessIntent


def test_an_empty_business_intent_object_is_rejected() -> None:
    """A model that returns {} must read as "no intent", not as a confident Create."""
    with pytest.raises(ValueError):
        BusinessIntent.model_validate({})


def test_a_business_intent_with_one_real_reading_still_validates() -> None:
    """A partially read request is a reading; only a wholly empty object is rejected."""
    intent = BusinessIntent.model_validate(
        {"operation_type": "Modify", "task_description": "Update the running task."}
    )

    assert intent.operation_type == "Modify"
