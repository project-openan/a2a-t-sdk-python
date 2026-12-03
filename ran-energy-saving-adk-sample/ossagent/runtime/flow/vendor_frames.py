"""Decoding of vendor Negotiation-T frames."""


import json
import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Final

from protocol.messages import (
    decode_extension_value,
)

_LOGGER = logging.getLogger("ran_energy_saving.client_flow")

#: Typed fields a vendor Negotiation-T body spells on the wire. A body whose envelope the client
#: cannot parse still contains them verbatim, so reading them from the raw value is the last-resort
#: signal. They are only ever read, never interpreted here.
_VENDOR_NEGOTIATION_TYPE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r'"negotiationType"\s*:\s*"([^"\\]+)"'
)
_VENDOR_TEMPLATE_URI_PATTERN: Final[re.Pattern[str]] = re.compile(r'"templateUri"\s*:\s*"([^"\\]+)"')
_VENDOR_TEXT_PATTERN: Final[re.Pattern[str]] = re.compile(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"')

#: The performative typed inside a vendor Negotiation-T body (``responseMetadata``).
_VENDOR_PERFORMATIVE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r'"performative"\s*:\s*"([A-Za-z]+)"'
)

#: Round budget of a negotiation whose inbound frame carries no ``negotiationContext``.
_DEFAULT_INFERRED_MAX_ROUNDS: Final[int] = 5

#: Markers that identify an unparsable value as a vendor message envelope. Reading a field out of
#: the raw string is only allowed inside the ``responseMetadata`` block of such an envelope, so a
#: field quoted in prose or under an unrelated sibling key can never type the proposal.
_VENDOR_MESSAGE_PATTERN: Final[re.Pattern[str]] = re.compile(r'[{,]\s*"(?:message|messages)"\s*:')
_VENDOR_RESPONSE_METADATA_PATTERN: Final[re.Pattern[str]] = re.compile(
    r'[{,]\s*"responseMetadata"\s*:\s*\{'
)

#: Characters that open a JSON document; anything else is rendered text the heading fallback reads.
_JSON_OPENERS: Final[frozenset[str]] = frozenset({"{", "["})

#: Keys that carry the message entries of one vendor envelope.
_ENVELOPE_KEYS: Final[tuple[str, ...]] = ("message", "messages")

#: Spellings of the nested typed metadata key a model may produce.
_RESPONSE_METADATA_KEYS: Final[tuple[str, ...]] = ("responseMetadata", "response_metadata")

#: How many extra JSON layers a double-encoded value may carry before the client stops unwrapping.
_MAX_NESTED_DECODE_DEPTH: Final[int] = 2

#: How many embedded JSON candidates one prose value may be scanned for.
_MAX_EMBEDDED_CANDIDATES: Final[int] = 5

#: How many opening braces one prose value may be tried against, before the scan gives up.
_MAX_EMBEDDED_ATTEMPTS: Final[int] = 32

#: Longest value scanned for an embedded JSON document; vendor bodies are far smaller.
_MAX_EMBEDDED_SCAN_LENGTH: Final[int] = 200_000

#: Most JSON nodes inspected when looking for an envelope; a proposal is near the root.
_MAX_ENVELOPE_NODES: Final[int] = 10_000

#: Markers that identify a quoted example rather than a wrapper around the real document.
_EXAMPLE_MARKERS: Final[tuple[str, ...]] = ("example", "sample", "e.g.", "for instance")

#: Code-fence markers around an embedded document (the optional language tag is dropped too).
_FENCE_MARKER_PATTERN: Final[re.Pattern[str]] = re.compile(r"```[A-Za-z0-9_-]*")
_SENTENCE_END_PATTERN: Final[re.Pattern[str]] = re.compile(r"[.!?](?:\s|$)")
_HEADING_LINE_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s{0,3}#{1,6}\s+\S.*")


@dataclass(frozen=True, slots=True)
class _VendorFrame:
    """One inbound Negotiation-T value decoded once, with every repair it needed.

    Building this once keeps typing, prose extraction and context salvage on the same decoded
    document instead of each helper decoding the value again with slightly different rules.
    """

    raw: object
    documents: tuple[Mapping[str, object], ...]
    response_metadatas: tuple[Mapping[str, object], ...]
    raw_typed_fields: tuple[str | None, str | None]
    text: str | None
    contexts: tuple[Mapping[str, object], ...]
    rules: tuple[str, ...]


def _looks_like_envelope(value: object) -> bool:
    """Report whether a decoded JSON value carries a vendor message envelope.

    Only ``message`` / ``messages`` counts: a bare ``responseMetadata`` object quoted as an example
    in prose is not a proposal, so it must not type one. The walk is iterative because a
    model-generated value can nest lists deeply enough to exhaust the Python stack.
    """
    stack: list[object] = [value]
    visited = 0
    while stack:
        item = stack.pop()
        if isinstance(item, Mapping):
            if any(key in item for key in _ENVELOPE_KEYS):
                return True
            continue
        if not isinstance(item, list):
            continue
        visited += 1
        if visited > _MAX_ENVELOPE_NODES:
            return False
        stack.extend(item)
    return False


def _balanced_json_end(text: str, start: int) -> int | None:
    """Return the end index (exclusive) of the JSON document opening at ``start``, if balanced."""
    opener = text[start]
    closers = ["}" if opener == "{" else "]"]
    in_string = False
    escape = False
    for index in range(start + 1, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            closers.append("}" if char == "{" else "]")
        elif char in "}]":
            if not closers or char != closers[-1]:
                return None
            closers.pop()
            if not closers:
                return index + 1
    return None


def _embedded_json_candidates(text: str) -> Iterator[tuple[int, int]]:
    """Yield the span of each balanced JSON document embedded in prose, in opening order."""
    if len(text) > _MAX_EMBEDDED_SCAN_LENGTH:
        return
    yielded = 0
    attempts = 0
    for start, char in enumerate(text):
        if char not in _JSON_OPENERS:
            continue
        attempts += 1
        if attempts > _MAX_EMBEDDED_ATTEMPTS:
            # An unbalanced-brace value would otherwise rescan the tail once per opener.
            return
        end = _balanced_json_end(text, start)
        if end is None:
            continue
        yield start, end
        yielded += 1
        if yielded >= _MAX_EMBEDDED_CANDIDATES:
            return


def _embedded_is_wrapper(outside: str) -> bool:
    """Report whether the prose around an embedded document is only a wrapper.

    A code fence, a short lead-in ("Here is the proposal:") or a short sign-off is a wrapper, so
    the embedded document is the body. Substantive prose, a heading followed by prose, or an
    explicit example marker means the document is quoted inside the proposal, not the proposal.
    """
    text = _FENCE_MARKER_PATTERN.sub(" ", outside)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return True
    joined = " ".join(lines)
    lowered = joined.lower()
    if any(marker in lowered for marker in _EXAMPLE_MARKERS):
        return False
    if len(lines) == 1 and _HEADING_LINE_PATTERN.fullmatch(lines[0]):
        return True
    if len(lines) > 2:
        return False
    if len(_SENTENCE_END_PATTERN.findall(joined)) > 1:
        return False
    return all(line.endswith(":") or len(line) <= 40 for line in lines)


def _decode_one_json_layer(value: str) -> object:
    """Decode one JSON layer, also accepting a bare JSON string literal as the whole value."""
    decoded = decode_extension_value(value)
    if decoded is not value:
        return decoded
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            return value
        return parsed if isinstance(parsed, str) else value
    return value


def _decoded_mapping(value: object) -> Mapping[str, object] | None:
    """Return a JSON object from a value that may be encoded more than once."""
    for _ in range(_MAX_NESTED_DECODE_DEPTH + 1):
        if isinstance(value, Mapping):
            return value
        if not isinstance(value, str):
            return None
        decoded = _decode_one_json_layer(value)
        if decoded is value:
            return None
        value = decoded
    return None


def _decode_documents(
    value: object,
) -> tuple[list[Mapping[str, object]], object, list[str]]:
    """Decode one extension value into vendor envelopes, recording every repair used.

    A model-generated value may arrive as a JSON string, as a JSON string containing another JSON
    string, or as a JSON document wrapped in a code fence or prose. Only a document that carries a
    vendor message envelope is accepted from a prose scan, so JSON quoted as an example is never
    mistaken for the proposal.
    """
    rules: list[str] = []
    current = value
    for depth in range(_MAX_NESTED_DECODE_DEPTH + 1):
        if not isinstance(current, str):
            break
        decoded = _decode_one_json_layer(current)
        if decoded is current:
            break
        if isinstance(decoded, (Mapping, list)):
            # A JSON string is the vendor's normal encoding, not a repair. Only an extra layer is
            # worth naming; logging every normal round as repaired would drown the real cases.
            if depth > 0:
                rules.append("decode.nested")
            current = decoded
            break
        if not isinstance(decoded, str):
            break
        rules.append("decode.nested")
        current = decoded
    if isinstance(current, str) and current.lstrip()[:1] not in (*_JSON_OPENERS, '"'):
        # Embedded extraction is for prose and code fences. A value that already opens as JSON
        # (or a string literal) is truncated or malformed; scanning inside it would lift a nested
        # fragment out of context and call it the document.
        for start, end in _embedded_json_candidates(current):
            decoded = decode_extension_value(current[start:end])
            if not isinstance(decoded, (Mapping, list)) or not _looks_like_envelope(decoded):
                continue
            if not _embedded_is_wrapper(current[:start] + current[end:]):
                rules.append("decode.embeddedRejected")
                continue
            rules.append("decode.embedded")
            current = decoded
            break
    documents: list[Mapping[str, object]] = []
    if isinstance(current, Mapping):
        documents.append(current)
    elif isinstance(current, list):
        for item in current:
            if isinstance(item, Mapping):
                documents.append(item)
                continue
            decoded = _decode_one_json_layer(item) if isinstance(item, str) else item
            if isinstance(decoded, Mapping):
                documents.append(decoded)
                rules.append("decode.listItem")
            elif isinstance(decoded, list):
                nested = [entry for entry in decoded if isinstance(entry, Mapping)]
                if nested:
                    documents.extend(nested)
                    rules.append("decode.listItem")
    return documents, current, list(dict.fromkeys(rules))


def _vendor_message_entries(document: Mapping[str, object]) -> list[Mapping[str, object]]:
    """Return the message entries of one vendor envelope (``message`` is a list on the wire)."""
    for key in _ENVELOPE_KEYS:
        message = document.get(key)
        if isinstance(message, list):
            return [entry for entry in message if isinstance(entry, Mapping)]
        if isinstance(message, Mapping):
            return [message]
    return []


def _response_metadata_mapping(container: Mapping[str, object]) -> Mapping[str, object] | None:
    """Return one container's ``responseMetadata`` block, decoding a JSON-string block."""
    for key in _RESPONSE_METADATA_KEYS:
        decoded = _decoded_mapping(container.get(key))
        if decoded is not None:
            return decoded
    return None


def _context_mapping(value: object) -> Mapping[str, object] | None:
    """Return one ``negotiationContext`` mapping, decoding a JSON-string context."""
    return _decoded_mapping(value)


def _vendor_blocks(document: Mapping[str, object]) -> list[Mapping[str, object]]:
    """Return every metadata-bearing block of one vendor envelope."""
    blocks: list[Mapping[str, object]] = [document]
    for entry in _vendor_message_entries(document):
        blocks.append(entry)
        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            blocks.append(metadata)
        parts = entry.get("parts")
        if isinstance(parts, Mapping):
            blocks.append(parts)
        elif isinstance(parts, list):
            blocks.extend(part for part in parts if isinstance(part, Mapping))
    return blocks


def _vendor_response_metadatas(documents: list[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Return every ``responseMetadata`` mapping of the decoded vendor documents.

    The vendor EMS nests it under ``message[*].metadata``; a model may also put it on the document
    root, on a message entry, or on an A2A part, and may serialize the block itself as a JSON
    string. All matches are returned so an empty block cannot shadow a later typed one.
    """
    found: list[Mapping[str, object]] = []
    seen: set[int] = set()
    for document in documents:
        for block in _vendor_blocks(document):
            response_metadata = _response_metadata_mapping(block)
            if response_metadata is None or id(response_metadata) in seen:
                continue
            seen.add(id(response_metadata))
            found.append(response_metadata)
    return found


def _entry_text(entry: Mapping[str, object]) -> str | None:
    """Return one message entry's prose, accepting the A2A ``parts`` and ``content`` spellings."""
    text = entry.get("text")
    if isinstance(text, str) and text.strip():
        return text
    parts = entry.get("parts")
    if isinstance(parts, Mapping):
        parts = [parts]
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            part_text = part.get("text")
            if isinstance(part_text, str) and part_text.strip():
                return part_text
    content = entry.get("content")
    if isinstance(content, str) and content.strip():
        return content
    return None


def _vendor_text_from_documents(documents: list[Mapping[str, object]]) -> str | None:
    """Return the first non-empty message prose of the decoded vendor documents."""
    for document in documents:
        for entry in _vendor_message_entries(document):
            text = _entry_text(entry)
            if text is not None:
                return text
    return None


def _vendor_text_from_raw(value: object) -> str | None:
    """Return the prose of a value that did not decode into an envelope."""
    if not isinstance(value, str):
        return None
    if value.lstrip()[:1] in _JSON_OPENERS and _VENDOR_MESSAGE_PATTERN.search(value):
        return _vendor_raw_text(value)
    return value


def _vendor_raw_text(content: str) -> str | None:
    """Read the ``message[*].text`` field out of a JSON body the client could not parse.

    The value is the vendor's own field, JSON-escaped inside the envelope, so it is unescaped with
    the JSON rules before use. A body with no such field yields ``None``, never the envelope.
    """
    match = _VENDOR_TEXT_PATTERN.search(content)
    if match is None:
        return None
    try:
        return json.loads(f'"{match.group(1)}"')
    except ValueError:
        return match.group(1)
