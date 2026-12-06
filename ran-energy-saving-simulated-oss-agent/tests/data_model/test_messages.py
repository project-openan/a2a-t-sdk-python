"""Unit tests of the protocol metadata helpers (``protocol/messages.py``).

The sample adapts to the vendor wire shapes here (short extension keys, JSON-encoded extension
values); these tests pin that tolerance so it stays a sample concern and never leaks into the SDK.
"""

from __future__ import annotations

import pytest
from data_model.messages import decode_extension_value


def test_decode_extension_value_reads_a_json_object_string() -> None:
    assert decode_extension_value('{"message": []}') == {"message": []}


def test_decode_extension_value_reads_a_json_array_string() -> None:
    """The vendor also sends a list root; an object-only reader would drop the document."""
    assert decode_extension_value('[{"message": []}]') == [{"message": []}]


def test_decode_extension_value_reads_a_padded_json_document() -> None:
    assert decode_extension_value('  [{"message": []}]\n') == [{"message": []}]


def test_decode_extension_value_keeps_rendered_prompt_text() -> None:
    prompt = "## Operation Type\nCreate\n\n## Task Object\nArea A\n"
    assert decode_extension_value(prompt) == prompt


def test_decode_extension_value_keeps_malformed_or_truncated_json() -> None:
    truncated = '{"message": ['
    assert decode_extension_value(truncated) == truncated


@pytest.mark.parametrize("value", ["1", "true", '"bare string"', "[]x"])
def test_decode_extension_value_keeps_scalars_and_non_documents(value: str) -> None:
    """A scalar or a document followed by garbage is not the structured payload."""
    assert decode_extension_value(value) == value


def test_decode_extension_value_passes_structured_values_through_unchanged() -> None:
    payload = {"message": []}
    assert decode_extension_value(payload) is payload
    assert decode_extension_value([payload]) == [payload]
    assert decode_extension_value(None) is None
