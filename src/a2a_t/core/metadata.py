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

"""Metadata model of generated A2A-T messages.

Port of the Java ``core/model`` triple :class:`MetadataContent`, :class:`NegotiationContext` and
``NegotiationPerformative``, plus the extension URI constants of Java ``ExtensionUriConstants``. A
generated message travels in A2A-T metadata under its extension URI
together with the template it was rendered from and, for negotiation messages, the session context
of the negotiation it belongs to; :meth:`MetadataContent.build_metadata_content` builds that map.

The performative carries the communicative intent of a negotiation message (plan 7.5: a performative
is a speech act, not a state-machine phase). How a performative maps to a prompt template is a
concern of the negotiation layer, not of this module.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar, Final

__all__ = [
    "AUTHORIZATION_T_EXTENSION_URI",
    "NEGOTIATION_CONTEXT_METADATA_KEY",
    "NEGOTIATION_T_EXTENSION_URI",
    "NEGOTIATION_T_EXTENSION_URI_NL",
    "NOTIFICATION_T_EXTENSION_URI",
    "TASK_T_EXTENSION_URI",
    "TEMPLATE_URI_METADATA_KEY",
    "MetadataContent",
    "NegotiationContext",
    "NegotiationPerformative",
]

#: Metadata key carrying the template URI alongside the message itself.
TEMPLATE_URI_METADATA_KEY: Final[str] = "templateUri"

#: Metadata key carrying the negotiation session context alongside the message itself.
NEGOTIATION_CONTEXT_METADATA_KEY: Final[str] = "negotiationContext"

#: URI of the Task-T extension (Java ``ExtensionUriConstants``): the extension under which
#: generated task prompts travel in A2A-T metadata.
TASK_T_EXTENSION_URI: Final[str] = "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Task-T/v1"

#: URI of the Authorization-T extension (Java ``ExtensionUriConstants``).
AUTHORIZATION_T_EXTENSION_URI: Final[str] = (
    "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Authorization-T/v1"
)

#: URI of the Notification-T extension (Java ``ExtensionUriConstants``).
NOTIFICATION_T_EXTENSION_URI: Final[str] = (
    "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Notification-T/v1"
)

#: Canonical URI of the Negotiation-T extension (Java ``ExtensionUriConstants`` negotiation slice):
#: the URI under which generated negotiation messages travel in A2A-T metadata.
NEGOTIATION_T_EXTENSION_URI: Final[str] = (
    "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Negotiation-T/v1"
)

#: Legacy alias URI of the Negotiation-T extension, kept for runtime compatibility reads of
#: messages emitted under the ``NL`` naming; new metadata emission uses
#: :data:`NEGOTIATION_T_EXTENSION_URI`.
NEGOTIATION_T_EXTENSION_URI_NL: Final[str] = (
    "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Negotiation-T/NL/v1"
)


class NegotiationPerformative(StrEnum):
    """Performative (negotiation primitive) of a negotiation message.

    A performative expresses the communicative intent of a message within a negotiation session:
    ``PROPOSE`` puts a proposal on the table, ``ACCEPT`` and ``REJECT`` respond to a proposal, and
    ``ABORT`` terminates the session. The wire value of every constant is its upper-case name.
    """

    #: Puts a proposal on the table for the counterpart to evaluate.
    PROPOSE = "PROPOSE"

    #: Accepts the counterpart's latest proposal.
    ACCEPT = "ACCEPT"

    #: Rejects the counterpart's latest proposal.
    REJECT = "REJECT"

    #: Terminates the negotiation session before an agreement is reached.
    ABORT = "ABORT"

    @classmethod
    def try_parse(cls, value: str | None) -> NegotiationPerformative | None:
        """Parse the wire representation of a performative.

        Only the exact upper-case names of the four constants are accepted; lower-case, ``None``
        and unknown values yield ``None`` rather than raising (Java ``Optional`` parity).

        Args:
            value: candidate wire value, may be ``None``.

        Returns:
            the matching performative, or ``None`` when the value is not an exact match.
        """
        if value is None:
            return None
        for performative in cls:
            if performative.value == value:
                return performative
        return None


@dataclass(frozen=True, slots=True)
class NegotiationContext:
    """Session context carried by every negotiation message.

    The context identifies one negotiation session, tracks the current round, and bounds how many
    rounds the session may run. A context is immutable; advancing to the next round produces a new
    instance.

    The ``performative`` carries the communicative intent of the message the context travels with.
    On an incoming message it is the performative of that message; the generation pipeline stamps
    the performative of the operation it performs on the output context, mirroring the nested
    ``negotiationContext`` structure of the A2A-T Negotiation-T specification. It must be a
    :class:`NegotiationPerformative` member: the wire name (``"PROPOSE"``) is rejected here and
    parsed by :meth:`from_wire`.

    ``round`` and ``max_rounds`` are integers. The A2A transport keeps ``Message.metadata`` in a
    protobuf ``Struct``, whose only number type is a double, so a context sent as ``round: 1``
    arrives as ``round: 1.0``. The constructor therefore accepts integral numbers (``1`` and
    ``1.0``) and stores them as ``int``; fractional numbers, strings and booleans are rejected.
    Read an incoming context with :meth:`from_metadata` rather than converting the fields by hand.

    Attributes:
        id: unique identifier of the negotiation session, expected to be a UUID.
        round: current negotiation round, 1-based.
        max_rounds: maximum number of rounds before the negotiation must end.
        performative: communicative intent of the message this context travels with.
    """

    id: str
    round: int
    max_rounds: int
    performative: NegotiationPerformative

    #: Default round budget applied when a caller does not specify one.
    DEFAULT_MAX_ROUNDS: ClassVar[int] = 5

    def __post_init__(self) -> None:
        """Validate the context fields.

        Integral numbers given for ``round`` and ``max_rounds`` (``1.0`` as read back from a
        protobuf ``Struct``) are stored as ``int``.

        Raises:
            ValueError: when the id is not a non-blank string, ``round`` or ``max_rounds`` is not
                an integral number (fractional numbers, strings and booleans included), the round
                is below 1, ``max_rounds`` is below 1, or the performative is not a
                :class:`NegotiationPerformative` (``None`` and strings such as ``"PROPOSE"``
                included).
        """
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Negotiation context id must not be blank.")
        # Frozen dataclass: normalise the integral fields in place (1.0 -> 1).
        object.__setattr__(self, "round", _wire_int("round", self.round))
        object.__setattr__(self, "max_rounds", _wire_int("maxRounds", self.max_rounds))
        if self.round < 1:
            raise ValueError(f"Negotiation context round must be a positive integer but was {self.round}.")
        if self.max_rounds < 1:
            raise ValueError(f"Negotiation context maxRounds must be a positive integer but was {self.max_rounds}.")
        if self.performative is None:
            raise ValueError("Negotiation context performative must not be null.")
        if not isinstance(self.performative, NegotiationPerformative):
            raise ValueError(
                f"Negotiation context performative must be a NegotiationPerformative but was {self.performative!r}."
            )

    @classmethod
    def from_metadata(cls, metadata: Mapping[str, object]) -> NegotiationContext | None:
        """Read the negotiation context carried in the metadata of an incoming message.

        This is the reader every receiver should use, so that all components treat the wire
        values the same way: it accepts ``round`` and ``maxRounds`` as ``1`` or ``1.0`` (the
        transport delivers the integers of :meth:`MetadataContent.build_metadata_content` as
        integral doubles) and rejects fractional numbers, strings and booleans.

        Args:
            metadata: metadata map of the incoming message, as a plain mapping (for example
                ``MessageToDict(message)["metadata"]`` or ``dict(message.metadata)``).

        Returns:
            the parsed context, or ``None`` when the metadata carries no ``negotiationContext``
            entry (a non-negotiation message).

        Raises:
            ValueError: when a ``negotiationContext`` entry is present but malformed; see
                :meth:`from_wire`.
        """
        raw = metadata.get(NEGOTIATION_CONTEXT_METADATA_KEY)
        if raw is None:
            return None
        return cls.from_wire(raw)

    @classmethod
    def from_wire(cls, raw: object) -> NegotiationContext:
        """Build a context from the nested ``negotiationContext`` map of the wire format.

        The map holds ``id`` (non-blank string), ``round`` (integral number, at least 1),
        ``maxRounds`` (integral number, at least 1; :attr:`DEFAULT_MAX_ROUNDS` when absent) and
        ``performative`` (exact upper-case name of a :class:`NegotiationPerformative`).

        Args:
            raw: the value of the ``negotiationContext`` metadata entry.

        Returns:
            the parsed context, with ``round`` and ``max_rounds`` as ``int``.

        Raises:
            ValueError: when ``raw`` is not a map, a required field is missing, or a field does
                not pass the checks above.
        """
        if not isinstance(raw, Mapping):
            raise ValueError(f"Negotiation context must be a map but was {type(raw).__name__}.")
        for field in ("id", "round", "performative"):
            if field not in raw:
                raise ValueError(f"Negotiation context is missing the {field!r} field.")
        performative_value = raw["performative"]
        performative = (
            NegotiationPerformative.try_parse(performative_value) if isinstance(performative_value, str) else None
        )
        if performative is None:
            raise ValueError(f"Negotiation context performative is not a known value: {performative_value!r}.")
        return cls(
            id=raw["id"],  # types are checked in __post_init__
            round=raw["round"],
            max_rounds=raw.get("maxRounds", cls.DEFAULT_MAX_ROUNDS),
            performative=performative,
        )

    @classmethod
    def of(cls, id: str, round: int, performative: NegotiationPerformative) -> NegotiationContext:
        """Create a context using the default round budget.

        Args:
            id: unique identifier of the negotiation session.
            round: current negotiation round, 1-based.
            performative: communicative intent of the message this context travels with.

        Returns:
            a new negotiation context with :attr:`DEFAULT_MAX_ROUNDS` as the round budget.
        """
        return cls(id, round, cls.DEFAULT_MAX_ROUNDS, performative)

    def next_round(self) -> NegotiationContext:
        """Return the context for the next round, leaving this context unchanged.

        The returned context keeps this context's performative: the performative of an outbound
        message is decided by the generation pipeline, which stamps the operation's performative
        on the context it emits.

        Returns:
            a new negotiation context whose round is one greater than the current round.
        """
        return NegotiationContext(self.id, self.round + 1, self.max_rounds, self.performative)

    def with_performative(self, performative: NegotiationPerformative) -> NegotiationContext:
        """Return a copy of this context stamped with the given performative.

        Args:
            performative: communicative intent to stamp on the copy.

        Returns:
            a new negotiation context with the same ``id``, ``round`` and ``max_rounds`` as this
            context.

        Raises:
            ValueError: when the performative is not a :class:`NegotiationPerformative`
                (``None`` included).
        """
        return NegotiationContext(self.id, self.round, self.max_rounds, performative)

    def is_exhausted(self) -> bool:
        """Report whether the round budget has been exceeded.

        A context whose round equals ``max_rounds`` is not exhausted yet; only rounds strictly
        beyond the budget are.

        Returns:
            ``True`` when the current round is greater than ``max_rounds``.
        """
        return self.round > self.max_rounds


def _wire_int(field: str, value: object) -> int:
    """Return ``value`` as an ``int`` when it is an integral number (``1`` or ``1.0``).

    Protobuf ``Struct`` values have a single number type (double), so integers sent in A2A
    metadata come back as integral floats. Booleans (an ``int`` subclass in Python), fractional
    numbers, NaN, infinities and non-numbers are rejected.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Negotiation context {field} must be an integer but was {value!r}.")
    try:
        integral = int(value)
    except (OverflowError, ValueError):
        raise ValueError(f"Negotiation context {field} must be an integer but was {value!r}.") from None
    if integral != value:
        raise ValueError(f"Negotiation context {field} must be an integer but was {value!r}.")
    return integral


@dataclass(frozen=True, slots=True)
class MetadataContent:
    """Successful result of an A2A-T prompt generation call.

    Attributes:
        template_uri: URI of the template the message was generated from; ``None`` when unknown.
        prompt_text: rendered prompt text; ``None`` when not yet rendered.
        extension_uri: TMF extension URI under which the message travels in A2A-T metadata.
        negotiation_context: negotiation session context; ``None`` for non-negotiation messages.
    """

    template_uri: str | None
    prompt_text: str | None
    extension_uri: str
    negotiation_context: NegotiationContext | None = None

    def build_metadata_content(self) -> dict[str, object]:
        """Build the A2A-T metadata map for this generated message.

        The returned map always contains the extension URI mapping to the rendered message and
        ``templateUri`` mapping to the template URI, in that order. When a negotiation context is
        present it additionally carries ``negotiationContext`` mapping to a nested map with the
        ``id``, ``round``, ``maxRounds`` and ``performative`` fields, in that order, the
        performative holding its upper-case wire name. Non-negotiation messages omit the
        ``negotiationContext`` key entirely. Repeated calls return equal maps.

        Returns:
            a newly built metadata map with the extension URI, ``templateUri`` and, for negotiation
            messages, ``negotiationContext`` keys.
        """
        metadata: dict[str, object] = {
            self.extension_uri: self.prompt_text,
            TEMPLATE_URI_METADATA_KEY: self.template_uri,
        }
        context = self.negotiation_context
        if context is not None:
            metadata[NEGOTIATION_CONTEXT_METADATA_KEY] = {
                "id": context.id,
                "round": context.round,
                "maxRounds": context.max_rounds,
                "performative": context.performative.value,
            }
        return metadata
