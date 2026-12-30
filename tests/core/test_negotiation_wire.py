# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Wire contract of the negotiation context (issue #129).

A2A keeps ``Message.metadata`` in a protobuf ``Struct``, whose only number type is a double: the
integers ``round`` and ``maxRounds`` arrive as ``1.0`` and ``5.0``. ``NegotiationContext`` accepts
integral numbers and stores them as ``int``; :meth:`NegotiationContext.from_metadata` is the one
reader for incoming metadata and rejects fractional numbers, strings and booleans.

The ``performative`` travels as its upper-case name. :meth:`NegotiationContext.from_wire` parses it
into the :class:`NegotiationPerformative` member, and the constructor accepts nothing else, so a
plain string such as ``"PROPOSE"`` fails when the context is built, not later when its metadata is.
"""

from __future__ import annotations

import math

import pytest

from a2a_t.core.metadata import (
    NEGOTIATION_CONTEXT_METADATA_KEY,
    NEGOTIATION_T_EXTENSION_URI,
    MetadataContent,
    NegotiationContext,
    NegotiationPerformative,
)
from a2a_t.core.standard_templates import INFORMATION_NEGOTIATION_PROPOSE_URI

SESSION_ID = "7562d7d4-10a5-49e6-ab53-8c7a06acf9b8"

NOT_INTEGERS = [1.5, "1", True, False, None, math.nan, math.inf, [1], {"value": 1}]
NOT_INTEGER_IDS = ["1.5", "str", "true", "false", "none", "nan", "inf", "list", "dict"]

NOT_PERFORMATIVES = ["PROPOSE", "propose", "bogus", "", 1]
NOT_PERFORMATIVE_IDS = ["wire-name", "lower", "unknown", "empty", "int"]


def _wire(**overrides: object) -> dict[str, object]:
    raw: dict[str, object] = {"id": SESSION_ID, "round": 1.0, "maxRounds": 5.0, "performative": "PROPOSE"}
    raw.update(overrides)
    return raw


# --- constructor ------------------------------------------------------------------------------


def test_integral_floats_are_stored_as_int() -> None:
    context = NegotiationContext(SESSION_ID, 1.0, 5.0, NegotiationPerformative.PROPOSE)  # type: ignore[arg-type]

    assert context.round == 1 and type(context.round) is int
    assert context.max_rounds == 5 and type(context.max_rounds) is int


def test_next_round_of_a_wire_context_stays_int() -> None:
    context = NegotiationContext(SESSION_ID, 2.0, 5.0, NegotiationPerformative.PROPOSE)  # type: ignore[arg-type]

    advanced = context.next_round()

    assert advanced.round == 3 and type(advanced.round) is int


@pytest.mark.parametrize("value", NOT_INTEGERS, ids=NOT_INTEGER_IDS)
def test_round_that_is_not_an_integer_is_rejected(value: object) -> None:
    with pytest.raises(ValueError, match="round must be an integer"):
        NegotiationContext(SESSION_ID, value, 5, NegotiationPerformative.PROPOSE)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", NOT_INTEGERS, ids=NOT_INTEGER_IDS)
def test_max_rounds_that_is_not_an_integer_is_rejected(value: object) -> None:
    with pytest.raises(ValueError, match="maxRounds must be an integer"):
        NegotiationContext(SESSION_ID, 1, value, NegotiationPerformative.PROPOSE)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [None, 7, ""], ids=["none", "int", "empty"])
def test_id_that_is_not_a_non_blank_string_is_rejected(value: object) -> None:
    with pytest.raises(ValueError, match="id must not be blank"):
        NegotiationContext(value, 1, 5, NegotiationPerformative.PROPOSE)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", NOT_PERFORMATIVES, ids=NOT_PERFORMATIVE_IDS)
def test_performative_that_is_not_a_negotiation_performative_is_rejected(value: object) -> None:
    with pytest.raises(ValueError, match="performative must be a NegotiationPerformative"):
        NegotiationContext(SESSION_ID, 1, 5, value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", NOT_PERFORMATIVES, ids=NOT_PERFORMATIVE_IDS)
def test_of_and_with_performative_reject_a_performative_that_is_not_a_negotiation_performative(
    value: object,
) -> None:
    context = NegotiationContext(SESSION_ID, 1, 5, NegotiationPerformative.PROPOSE)

    with pytest.raises(ValueError, match="performative must be a NegotiationPerformative"):
        NegotiationContext.of(SESSION_ID, 1, value)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="performative must be a NegotiationPerformative"):
        context.with_performative(value)  # type: ignore[arg-type]


# --- from_metadata / from_wire ----------------------------------------------------------------


def test_from_metadata_returns_none_without_a_negotiation_context() -> None:
    assert NegotiationContext.from_metadata({NEGOTIATION_T_EXTENSION_URI: "text"}) is None


@pytest.mark.parametrize(("round_", "max_rounds"), [(1, 5), (1.0, 5.0)], ids=["int", "integral-float"])
def test_from_metadata_reads_int_and_integral_float(round_: object, max_rounds: object) -> None:
    metadata = {NEGOTIATION_CONTEXT_METADATA_KEY: _wire(round=round_, maxRounds=max_rounds)}

    context = NegotiationContext.from_metadata(metadata)

    assert context == NegotiationContext(SESSION_ID, 1, 5, NegotiationPerformative.PROPOSE)
    assert type(context.round) is int and type(context.max_rounds) is int


def test_from_wire_applies_the_default_round_budget_when_max_rounds_is_absent() -> None:
    raw = _wire()
    del raw["maxRounds"]

    assert NegotiationContext.from_wire(raw).max_rounds == NegotiationContext.DEFAULT_MAX_ROUNDS


@pytest.mark.parametrize("field", ["id", "round", "performative"])
def test_from_wire_rejects_a_missing_required_field(field: str) -> None:
    raw = _wire()
    del raw[field]

    with pytest.raises(ValueError, match=f"missing the '{field}' field"):
        NegotiationContext.from_wire(raw)


@pytest.mark.parametrize("value", NOT_INTEGERS, ids=NOT_INTEGER_IDS)
def test_from_metadata_rejects_a_round_that_is_not_an_integer(value: object) -> None:
    with pytest.raises(ValueError, match="round must be an integer"):
        NegotiationContext.from_metadata({NEGOTIATION_CONTEXT_METADATA_KEY: _wire(round=value)})


@pytest.mark.parametrize("performative", list(NegotiationPerformative), ids=lambda p: p.value)
def test_from_wire_parses_the_performative_name_into_the_enum_member(performative: NegotiationPerformative) -> None:
    context = NegotiationContext.from_wire(_wire(performative=performative.value))

    assert context.performative is performative


@pytest.mark.parametrize("value", ["propose", "OFFER", "", None, 1], ids=["lower", "unknown", "empty", "none", "int"])
def test_from_wire_rejects_an_unknown_performative(value: object) -> None:
    with pytest.raises(ValueError, match="performative is not a known value"):
        NegotiationContext.from_wire(_wire(performative=value))


@pytest.mark.parametrize("value", ["{}", [], 1], ids=["string", "list", "int"])
def test_from_wire_rejects_a_value_that_is_not_a_map(value: object) -> None:
    with pytest.raises(ValueError, match="must be a map"):
        NegotiationContext.from_metadata({NEGOTIATION_CONTEXT_METADATA_KEY: value})


def test_from_metadata_reads_what_build_metadata_content_writes() -> None:
    context = NegotiationContext(SESSION_ID, 2, 5, NegotiationPerformative.ACCEPT)
    content = MetadataContent(INFORMATION_NEGOTIATION_PROPOSE_URI, "text", NEGOTIATION_T_EXTENSION_URI, context)

    assert NegotiationContext.from_metadata(content.build_metadata_content()) == context


# --- protobuf Struct, as used by the a2a-sdk transport ----------------------------------------


def test_struct_round_trip_delivers_integral_floats_that_from_metadata_reads_as_int() -> None:
    """Pins the root cause: a ``Struct`` turns the integers into doubles.

    If the first assertion starts failing, the transport keeps integers again; the reader still
    works, and the wire-contract note in the developer guide can be revised.
    """
    json_format = pytest.importorskip("google.protobuf.json_format")
    struct_pb2 = pytest.importorskip("google.protobuf.struct_pb2")
    context = NegotiationContext(SESSION_ID, 1, 5, NegotiationPerformative.PROPOSE)
    content = MetadataContent(INFORMATION_NEGOTIATION_PROPOSE_URI, "text", NEGOTIATION_T_EXTENSION_URI, context)

    metadata = struct_pb2.Struct()
    metadata.update(content.build_metadata_content())
    received = json_format.MessageToDict(json_format.Parse(json_format.MessageToJson(metadata), struct_pb2.Struct()))

    wire_context = received[NEGOTIATION_CONTEXT_METADATA_KEY]
    assert type(wire_context["round"]) is float and type(wire_context["maxRounds"]) is float
    parsed = NegotiationContext.from_metadata(received)
    assert parsed == context
    assert type(parsed.round) is int and type(parsed.max_rounds) is int
