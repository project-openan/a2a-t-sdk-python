"""Typing and rendering of vendor Negotiation-T content."""


import json
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Final

from a2a.types import (
    TaskState,
)
from a2a_t.core.metadata import (
    NEGOTIATION_CONTEXT_METADATA_KEY,
    NEGOTIATION_T_EXTENSION_URI,
    TASK_T_EXTENSION_URI,
    TEMPLATE_URI_METADATA_KEY,
    NegotiationContext,
)
from a2a_t.negotiation.content import (
    FeasibilityEndingContent,
    InformationEndingContent,
    NegotiationConclusion,
    NegotiationEndingContent,
    NegotiationItem,
    TargetEndingContent,
)
from data_model.messages import (
    END_MESSAGE_TEXT,
    SAMPLE_NEGOTIATION_OPTIONS_METADATA_KEY,
    is_negotiation_message,
    metadata_to_dict,
    vendor_negotiation_value,
)
from data_model.negotiation_kind import (
    NegotiationKind,
    negotiation_kind_for_negotiation_type,
    negotiation_kind_for_propose_content,
    negotiation_kind_for_template_uri,
)
from data_model.target_grammar import find_segments, normalize_text
from data_model.models import (
    NegotiationDecision,
    NegotiationOptions,
    NegotiationProposeView,
)
from data_model.run_constants import (
    FINAL_STATE_INCOMPLETE,
    FINAL_STATE_NEGOTIATION_ENDED,
    FINAL_STATE_TASK_COMPLETED,
    FINAL_STATE_TASK_FAILED,
    FINAL_STATE_TASK_REJECTED,
    TERMINAL_TASK_STATE_NAMES,
    reports_failed_completion,
)
from data_model.task_schema import TASK_PARAM_SCHEMA

from ossagent.negotiation.domain.grounding import normalize
from ossagent.negotiation.domain.policy import agreed_target_value
from ossagent.a2a.a2at_client.protocol.constants import (
    _ERROR_NO_TEMPLATE_URI,
    _ERROR_UNKNOWN_KIND,
    _MISSING_ITEMS_PATTERN,
    _PROPOSE_TEMPLATE_URI_BY_KIND,
)
from ossagent.a2a.a2at_client.protocol.constants import RATE_TARGET_FIELD
from ossagent.a2a.a2at_client.protocol.errors import ClientFlowError
from ossagent.a2a.a2at_client.protocol.text import string_field as _string_field
from ossagent.a2a.a2at_client.protocol.vendor_frames import (
    _JSON_OPENERS,
    _VENDOR_MESSAGE_PATTERN,
    _VENDOR_NEGOTIATION_TYPE_PATTERN,
    _VENDOR_RESPONSE_METADATA_PATTERN,
    _VENDOR_TEMPLATE_URI_PATTERN,
    _context_mapping,
    _decode_documents,
    _response_metadata_mapping,
    _vendor_blocks,
    _vendor_response_metadatas,
    _vendor_text_from_documents,
    _vendor_text_from_raw,
    _VendorFrame,
)

_LOGGER = logging.getLogger("ran_energy_saving.client_flow")

def _read_vendor_frame(metadata: Mapping[str, object]) -> _VendorFrame:
    """Decode one inbound Negotiation-T metadata map once, recording the repairs it needed."""
    if not isinstance(metadata, Mapping):
        return _VendorFrame(None, (), (), (None, None), None, (), ())
    raw = vendor_negotiation_value(metadata)
    documents, flattened, rules = _decode_documents(raw)
    if documents:
        text = _vendor_text_from_documents(documents)
        raw_typed_fields: tuple[str | None, str | None] = (None, None)
    else:
        # A JSON-string value may hold rendered prose rather than an envelope; read the decoded
        # string, not the original encoding. A rejected embedded example leaves the raw prose.
        prose_value = flattened if isinstance(flattened, str) else raw
        text = _vendor_text_from_raw(prose_value)
        raw_typed_fields = _vendor_typed_fields(prose_value)
    contexts: list[Mapping[str, object]] = []
    seen_contexts: set[int] = set()

    def add_context(candidate: object) -> None:
        """Append one usable context mapping, deduplicated by identity."""
        mapping = _context_mapping(candidate)
        if mapping is None or id(mapping) in seen_contexts:
            return
        seen_contexts.add(id(mapping))
        contexts.append(mapping)

    add_context(metadata.get(NEGOTIATION_CONTEXT_METADATA_KEY))
    for document in documents:
        for block in _vendor_blocks(document):
            add_context(block.get(NEGOTIATION_CONTEXT_METADATA_KEY))
            response_metadata = _response_metadata_mapping(block)
            if response_metadata is not None:
                add_context(response_metadata.get(NEGOTIATION_CONTEXT_METADATA_KEY))
    return _VendorFrame(
        raw=raw,
        documents=tuple(documents),
        response_metadatas=tuple(_vendor_response_metadatas(documents)),
        raw_typed_fields=raw_typed_fields,
        text=text,
        contexts=tuple(contexts),
        rules=tuple(rules),
    )


def _vendor_typed_fields(content: object) -> tuple[str | None, str | None]:
    """Return the typed fields of a vendor message envelope the client could not parse.

    Reads the unparsed extension string, so it still works when the envelope is truncated. The
    scan is scoped to the ``responseMetadata`` block of a value that carries a ``message``
    envelope: a field quoted in prose, or one sitting under an unrelated sibling key, must never
    type a proposal. Returns ``None`` for each absent field and never interprets the value.
    """
    if not isinstance(content, str):
        return None, None
    if content.lstrip()[:1] not in _JSON_OPENERS:
        return None, None
    if _VENDOR_MESSAGE_PATTERN.search(content) is None:
        return None, None
    marker = _VENDOR_RESPONSE_METADATA_PATTERN.search(content)
    if marker is None:
        return None, None
    scope = content[marker.end() :]
    negotiation_type = _VENDOR_NEGOTIATION_TYPE_PATTERN.search(scope)
    template_uri = _VENDOR_TEMPLATE_URI_PATTERN.search(scope)
    return (
        negotiation_type.group(1) if negotiation_type is not None else None,
        template_uri.group(1) if template_uri is not None else None,
    )


#: Near-miss spellings of ``responseMetadata.negotiationType``.
_NEGOTIATION_TYPE_ALIASES: Final[dict[str, str]] = {
    "information": "information",
    "info": "information",
    "informationnegotiation": "information",
    "target": "target",
    "targetnegotiation": "target",
    "clarification": "clarification",
    "clarificationnegotiation": "clarification",
    "feasibility": "feasibility",
    "feasibilitynegotiation": "feasibility",
}

#: Near-miss spellings of a ``Negotiation-T`` template kind segment.
_TEMPLATE_SEGMENT_ALIASES: Final[dict[str, str]] = {
    "info": "information-negotiation",
    "information": "information-negotiation",
    "informationnegotiation": "information-negotiation",
    "target": "target-negotiation",
    "targetnegotiation": "target-negotiation",
    "clarification": "target-negotiation",
    "clarificationnegotiation": "target-negotiation",
    "feasibility": "feasibility-negotiation",
    "feasibilitynegotiation": "feasibility-negotiation",
}


def _vendor_kind_for_negotiation_type(value: object) -> NegotiationKind | None:
    """Return the kind named by a ``negotiationType`` in any near-miss spelling."""
    kind = negotiation_kind_for_negotiation_type(value)
    if kind is not None or not isinstance(value, str):
        return kind
    alias = _NEGOTIATION_TYPE_ALIASES.get(re.sub(r"[^a-z]", "", value.lower()))
    return negotiation_kind_for_negotiation_type(alias) if alias is not None else None


#: The vendor EMS sometimes stamps its generic propose template on a feasibility proposal, where
#: the sample (and the same vendor most of the time) sends ``feasibility-negotiation``. The generic
#: template names no kind, so it must not be treated as an unknown sample template.
_VENDOR_GENERIC_PROPOSE_URI: Final[str] = "Negotiation-T/common/propose/v1"


def _normalized_template_uri(value: str) -> str:
    """Return one template URI without URL decoration, casing or underscore spelling."""
    text = value.strip().strip("\"'")
    if "://" in text:
        text = text.split("://", 1)[1]
        text = text.split("/", 1)[1] if "/" in text else ""
    parts = [segment.strip() for segment in text.split("/") if segment.strip()]
    if parts and parts[0].lower() in {"negotiation-t", "negotiationt"}:
        parts[0] = "Negotiation-T"
    if len(parts) > 1:
        segment = parts[1].lower().replace("_", "-")
        parts[1] = _TEMPLATE_SEGMENT_ALIASES.get(segment, segment)
    return "/".join(parts)


def _is_generic_vendor_propose(value: object) -> bool:
    """Return whether a template URI is the vendor's kind-less ``common`` propose template."""
    return (
        isinstance(value, str)
        and _normalized_template_uri(value) == _VENDOR_GENERIC_PROPOSE_URI
    )


def _vendor_kind_for_template_uri(value: object) -> NegotiationKind | None:
    """Return the kind named by a template URI in any near-miss spelling."""
    if not isinstance(value, str):
        return None
    kind = negotiation_kind_for_template_uri(value)
    if kind is not None:
        return kind
    return negotiation_kind_for_template_uri(_normalized_template_uri(value))


def _kind_from_vendor_fields(negotiation_type: object, template_uri: object) -> NegotiationKind | None:
    """Return the kind named by a vendor ``negotiationType`` or nested ``templateUri``.

    ``negotiationType`` is the vendor's own typed field and outranks ``templateUri``, whose path
    does not follow the sample's template naming. A disagreement is logged, never silently
    resolved.
    """
    kind = _vendor_kind_for_negotiation_type(negotiation_type)
    uri_kind = _vendor_kind_for_template_uri(template_uri)
    if kind is not None:
        if uri_kind is not None and uri_kind is not kind:
            _LOGGER.warning(
                "vendor propose negotiationType=%s disagrees with its templateUri kind=%s; "
                "keeping negotiationType",
                negotiation_type,
                uri_kind.value,
            )
        return kind
    return uri_kind


def _kind_from_documents(documents: list[Mapping[str, object]]) -> NegotiationKind | None:
    """Return the kind named by the ``responseMetadata`` blocks of decoded documents."""
    kinds: list[NegotiationKind] = []
    for response_metadata in _vendor_response_metadatas(documents):
        kind = _kind_from_vendor_fields(
            response_metadata.get("negotiationType"), response_metadata.get("templateUri")
        )
        if kind is not None:
            kinds.append(kind)
    if len(set(kinds)) > 1:
        _LOGGER.warning(
            "vendor propose carries disagreeing typed metadata (%s); keeping the first",
            ", ".join(kind.value for kind in kinds),
        )
    return kinds[0] if kinds else None


def _vendor_propose_kind(frame: _VendorFrame) -> NegotiationKind | None:
    """Return the kind named by a vendor propose body, or ``None`` when it names none.

    A readable document is typed only by its own ``responseMetadata`` blocks, never by a field
    found elsewhere in the document. When the envelope does not parse at all (a root the client
    does not know, truncated JSON), the typed fields are read from the raw value but only inside
    its ``responseMetadata`` block, so a typed proposal is still typed instead of guessed from
    prose. ``None`` keeps the caller on its heading fallback or its loud failure.
    """
    if frame.documents:
        return _kind_from_documents(list(frame.documents))
    negotiation_type, template_uri = frame.raw_typed_fields
    if negotiation_type is None and template_uri is None:
        return None
    _LOGGER.warning(
        "vendor propose envelope was not readable as a document; typed fields read from its raw "
        "value (negotiationType=%s, templateUri=%s)",
        negotiation_type or "-",
        template_uri or "-",
    )
    return _kind_from_vendor_fields(negotiation_type, template_uri)


def _propose_diagnostics(
    metadata: Mapping[str, object],
    *,
    outer_template_uri: object = None,
    frame: _VendorFrame | None = None,
) -> str:
    """Describe what one inbound propose actually carried, for the log and the raised error."""
    keys = ", ".join(sorted(str(key) for key in metadata)) or "<none>"
    content = metadata.get(NEGOTIATION_T_EXTENSION_URI)
    if frame is not None and frame.documents:
        shape = "json"
    elif isinstance(content, str):
        shape = "json" if content.strip()[:1] in _JSON_OPENERS else "text"
    elif isinstance(content, Mapping):
        shape = "mapping"
    elif isinstance(content, list):
        shape = "list"
    else:
        shape = "absent"
    parts = [f"metadata keys: {keys}", f"Negotiation-T value: {shape}"]
    if outer_template_uri is not None:
        parts.append(f"outer templateUri: {outer_template_uri!r}")
    if frame is not None and frame.rules:
        parts.append(f"repairs: {', '.join(frame.rules)}")
    return "; ".join(parts)


def _resolve_propose_template(
    metadata: Mapping[str, object],
    frame: _VendorFrame,
    *,
    infer_missing_template_uri: bool,
) -> tuple[str, NegotiationKind, bool]:
    """Return one inbound propose's template URI, negotiation kind and whether it was inferred.

    A conformant propose carries a sample ``templateUri``. The vendor EMS instead names its own
    template (or omits it) and types the body through ``responseMetadata``, so with
    ``infer_missing_template_uri`` on, the typed fields of the body supply the kind and the
    canonical propose URI of that kind stands in for the unusable value. The resolution order is
    nested ``negotiationType``, nested ``templateUri``, the typed fields read from the raw value,
    then the opening heading of the unwrapped body. An untyped body still fails: guessing the kind
    would select the wrong decision prompt and the wrong reply template. The vendor's kind-less
    ``Negotiation-T/common/propose/v1`` is the one exception: it is a known template, the body
    still types it first, and only an untyped body falls back to feasibility.

    Args:
        metadata: A2A metadata map of the inbound propose.
        frame: the decoded inbound Negotiation-T value.
        infer_missing_template_uri: whether an unusable ``templateUri`` may be recovered from the
            propose body. Only the real-EMS client path turns this on.

    Returns:
        The template URI to report, the negotiation kind, and whether the URI was inferred.

    Raises:
        ClientFlowError: when the propose carries no usable template URI and its kind is not
            readable from the body. The message lists the metadata keys, the value shape and the
            outer URI so a field report is diagnosable without the raw frame.
    """
    value = metadata.get(TEMPLATE_URI_METADATA_KEY)
    generic_common = False
    if isinstance(value, str) and value.strip():
        kind = _vendor_kind_for_template_uri(value)
        if kind is not None:
            return value, kind, False
        generic_common = _is_generic_vendor_propose(value)
        if not infer_missing_template_uri:
            raise ClientFlowError(
                f"{_ERROR_UNKNOWN_KIND} templateUri={value} "
                f"({_propose_diagnostics(metadata, outer_template_uri=value, frame=frame)})"
            )
        if generic_common:
            _LOGGER.info(
                "the negotiation propose uses the vendor's generic template %r; "
                "typing it from the body",
                value,
            )
        else:
            _LOGGER.warning(
                "the negotiation propose template %r is not a sample negotiation template; "
                "inferring its kind from the body",
                value,
            )
    elif not infer_missing_template_uri:
        raise ClientFlowError(
            f"{_ERROR_NO_TEMPLATE_URI} ({_propose_diagnostics(metadata, frame=frame)})"
        )

    kind = _vendor_propose_kind(frame)
    if kind is None:
        kind = negotiation_kind_for_propose_content(frame.text)
    if kind is None and generic_common:
        # The generic template names no kind and the body types none. In this scenario the vendor
        # only starts a feasibility negotiation on a propose, so the compatibility fallback keeps
        # a valid run green instead of failing on a vendor template name.
        kind = NegotiationKind.FEASIBILITY
        _LOGGER.warning(
            "the vendor's generic propose template names no kind and its body names none; "
            "falling back to feasibility"
        )
    if kind is not None:
        if not generic_common:
            _LOGGER.warning(
                "the negotiation propose carries no usable outer template URI; inferred kind=%s "
                "from its responseMetadata, typed fields or heading",
                kind.value,
            )
        return _PROPOSE_TEMPLATE_URI_BY_KIND[kind.value], kind, True
    diagnostics = _propose_diagnostics(metadata, outer_template_uri=value, frame=frame)
    if isinstance(value, str) and value.strip():
        # The frame did carry a template URI; inference just could not type it. Reporting "no
        # template URI" here would misdirect the field investigation.
        _LOGGER.warning(
            "the negotiation propose template %r names no sample kind and its body names none (%s)",
            value,
            diagnostics,
        )
        raise ClientFlowError(f"{_ERROR_UNKNOWN_KIND} templateUri={value} ({diagnostics})")
    _LOGGER.warning("the negotiation propose carries no template URI (%s)", diagnostics)
    raise ClientFlowError(f"{_ERROR_NO_TEMPLATE_URI} ({diagnostics})")


def _propose_content(frame: _VendorFrame) -> tuple[str, tuple[str, ...]]:
    """Return the proposal prose, falling back to the raw value instead of an empty body."""
    if frame.text is not None:
        return frame.text, ()
    if not isinstance(frame.raw, str):
        if isinstance(frame.raw, (Mapping, list)):
            try:
                return json.dumps(frame.raw, ensure_ascii=False), ("body.raw",)
            except (TypeError, ValueError, RecursionError):
                return str(frame.raw), ("body.raw",)
        return "", ()
    return (frame.raw, ("body.raw",)) if frame.raw.strip() else ("", ())


def _propose_view(
    event: Mapping[str, object],
    metadata: Mapping[str, object],
    session: NegotiationContext,
    kind: NegotiationKind,
    template_uri: str,
    context_id: str,
    frame: _VendorFrame,
) -> tuple[NegotiationProposeView, tuple[str, ...]]:
    """Build the provider-facing view of one inbound server proposal.

    ``content`` is the rendered prose of the proposal, never the vendor's JSON envelope: the
    decision prompt, the grounding checks, the transcript and the approval card all consume it as
    the human-readable proposal body. When no prose can be read, the raw value is handed over
    instead of an empty string, and the fallback is named for the trace.
    """
    content, rules = _propose_content(frame)
    view = NegotiationProposeView(
        negotiation_id=session.id,
        kind=kind.value,
        round=session.round,
        max_rounds=session.max_rounds,
        content=content,
        performative=session.performative.value,
        template_uri=template_uri,
        context_id=_string_field(event, "context_id") or context_id,
        options=_proposal_options(metadata.get(SAMPLE_NEGOTIATION_OPTIONS_METADATA_KEY)),
    )
    return view, rules


def _proposal_options(value: object) -> NegotiationOptions | None:
    """Parse the sample-only option payload of one proposal, ignoring malformed metadata."""
    if not isinstance(value, Mapping):
        return None
    try:
        return NegotiationOptions.model_validate(value)
    except ValueError:
        return None


def _prefer_the_agreed_target(
    kind: NegotiationKind,
    filled: dict[str, object],
    decision: NegotiationDecision,
    propose: NegotiationProposeView,
    baseline: Mapping[str, object] | None,
) -> str | None:
    """Return (and apply) the target the accept actually agrees to.

    A feasibility/target accept must name the alternative, not the baseline the server rejected.
    When the decision supplies a target that value wins; otherwise the proposal's own alternative
    plus the operator's windows yields it deterministically (``agreed_target_value``). When neither
    names a value the baseline target is left untouched: it is still the task's throughput goal,
    so the refilled Task-T must keep it, and the accept text must simply not present it as a new
    agreement (see ``_agreed_values_line``).
    """
    if kind is NegotiationKind.INFORMATION:
        return None
    supplied = normalize_text((decision.filled_params or {}).get(RATE_TARGET_FIELD))
    if supplied is not None:
        filled[RATE_TARGET_FIELD] = supplied
        return supplied
    if kind is not NegotiationKind.FEASIBILITY:
        # ``agreed_target_value`` re-rates the operator's windows from the proposal's prose. That is
        # a feasibility derivation; a target negotiation's accepted plan must come from the
        # decision, never from a rate the proposal happened to mention.
        return None
    chosen_event = (decision.filled_params or {}).get("backgroundEvent")
    if isinstance(chosen_event, str) and chosen_event.strip():
        # The decision took the non-rate alternative (a shorter outage). Naming the rate cut would
        # claim a choice the client did not make.
        return None
    agreed = normalize_text(agreed_target_value(propose, filled)) or normalize_text(
        agreed_target_value(propose, {**(baseline or {}), **filled})
    )
    if agreed is not None:
        filled[RATE_TARGET_FIELD] = agreed
    return agreed


def _typed_accept_content(
    kind: NegotiationKind,
    filled: Mapping[str, object],
    decision: NegotiationDecision,
    baseline: Mapping[str, object] | None,
    agreed_target: str | None,
) -> NegotiationEndingContent | None:
    """Build the typed ending content of an accept, or ``None`` when the flow cannot type it.

    ``None`` keeps the from-text fallback for content the flow does not own (a reply with no text
    and no Task-T parameter the sample can map). Every branch here is deterministic: the values
    come from the decision, the agreed Task-T parameters or the proposal, never from a model
    re-reading the client's own accept text.
    """
    if kind is NegotiationKind.INFORMATION:
        allowed = TASK_PARAM_SCHEMA.get("properties")
        items: list[NegotiationItem] = []
        for name, raw in (decision.filled_params or {}).items():
            if not isinstance(allowed, Mapping) or name not in allowed:
                continue
            # The item value is the decision's own answer, never the merged Task-T value: a value
            # the flow could not refill (for example a loosely written rate) must not be replaced
            # by the baseline the request already carried.
            if raw is None or not str(raw).strip():
                continue
            value = normalize_text(raw) if name == RATE_TARGET_FIELD else None
            items.append(NegotiationItem(name, value or str(raw)))
        if items:
            return InformationEndingContent(NegotiationConclusion.ACCEPT, items)
        # A recorded answer that names no Task-T field is still the information the server asked
        # for: carry the reply itself as one result item. That keeps the accept on the deterministic
        # from-data path instead of a text extraction, and it never parses the reply into fields.
        reply = (decision.rationale or "").strip()
        if reply:
            return InformationEndingContent(NegotiationConclusion.ACCEPT, [NegotiationItem(reply, None)])
        return None
    if kind is NegotiationKind.TARGET:
        confirmation = (decision.confirmed_intent or "").strip()
        if confirmation and _contradicts_agreed_target(confirmation, agreed_target, baseline):
            _LOGGER.warning(
                "the confirmed intent names a target the accept does not agree to; using the "
                "deterministic confirmation instead"
            )
            confirmation = ""
        if not confirmation:
            confirmation = _agreed_values_line(filled, baseline=baseline)
        if not confirmation and agreed_target is not None:
            # The decision explicitly named this target even though it equals the baseline; an
            # accept that names nothing would fall back to a model extraction for no reason.
            confirmation = f"Rate guarantee target: {agreed_target}."
        if not confirmation:
            # A plain Accept click still confirms the server's proposal: the decision wording is
            # the confirmation. Never route this through the extractor, which has nothing to read.
            confirmation = (decision.rationale or "").strip() or "Accept the server's proposed adjustment."
        return TargetEndingContent(NegotiationConclusion.ACCEPT, confirmation, None)
    supplied_summary = (decision.feasibility_summary or "").strip()
    if supplied_summary and _contradicts_agreed_target(supplied_summary, agreed_target, baseline):
        _LOGGER.warning(
            "the decision summary names a target the accept does not agree to; using the "
            "deterministic summary instead"
        )
        supplied_summary = ""
    summary = supplied_summary or _feasibility_accept_summary(filled, baseline, agreed_target)
    return FeasibilityEndingContent(NegotiationConclusion.ACCEPT, summary)


def _contradicts_agreed_target(
    text: str,
    agreed_target: str | None,
    baseline: Mapping[str, object] | None,
) -> bool:
    """Return whether one text names a target segment the accept does not agree to.

    A summary may mention the previous rate ("reduced from 10Mbps to 2Mbps"); that rate is the
    baseline and is legitimate context. Only a segment in neither the agreement nor the baseline
    is an invention that must not go out as the result.
    """
    if agreed_target is None:
        return False
    allowed = {(segment.start, segment.end, segment.rate_mbps) for segment in find_segments(agreed_target)}
    allowed |= {
        (segment.start, segment.end, segment.rate_mbps)
        for segment in find_segments((baseline or {}).get(RATE_TARGET_FIELD))
    }
    claimed = {(segment.start, segment.end, segment.rate_mbps) for segment in find_segments(text)}
    return bool(claimed - allowed)


def _feasibility_accept_summary(
    filled: Mapping[str, object],
    baseline: Mapping[str, object] | None,
    agreed_target: str | None,
) -> str:
    """Render the feasibility result confirmation from the agreed values, never from a model.

    Only a target the accept actually agrees to is named: the untouched baseline rate is the goal
    the server rejected, so it must not appear as part of the agreement.
    """
    if agreed_target is not None:
        return f"Accepted the server's proposal: rate guarantee target {agreed_target}."
    values = _agreed_values_line(filled, baseline=baseline)
    if values:
        return f"Accepted the server's proposal: {values}"
    return "Accepted the server's proposed adjustment."


def _accept_text(
    kind: NegotiationKind,
    filled: Mapping[str, object],
    decision: NegotiationDecision,
    *,
    baseline: Mapping[str, object] | None = None,
) -> str:
    """Render the natural-language input of an accept for the proposal type.

    The agreed values are rendered by the flow, not carried by the model's prose. A real-EMS
    accept has no Task-T metadata: its text is the only thing the vendor reads, and a feasibility
    accept that does not name the alternative leaves the vendor executing the pre-negotiation
    rate. Only values the negotiation actually changed are included, because repeating the whole
    Task-T makes the Negotiation-T validator treat unrelated text as result content.
    """
    if kind is NegotiationKind.INFORMATION:
        # The information accept result must answer the requested item only. Repeating every base
        # Task-T field (region, description, ...) makes the Negotiation-T validator treat unrelated
        # text as result content and, on live models, reject the accept. The decision only answers
        # the items it actually filled; nothing is appended from configuration.
        allowed = TASK_PARAM_SCHEMA.get("properties")
        requested = [
            name for name in (decision.filled_params or {}) if isinstance(allowed, Mapping) and name in allowed
        ]
        if requested:
            items = " ".join(f"{name}: {filled.get(name, '')}." for name in requested)
            return f"Accept. {items}".strip()
        # A single-input answer that the deterministic bridge could not map still needs to reach
        # the peer as the accept content: the operator's own text is the answer.
        return f"Accept. {(decision.rationale or '').strip()}".strip()
    confirmation = decision.confirmed_intent if kind is NegotiationKind.TARGET else decision.feasibility_summary
    values = _agreed_values_line(filled, baseline=baseline)
    body = " ".join(part for part in (values, confirmation or "") if part).strip()
    if not body:
        # A bare ``Accept.`` gives the extraction nothing to read and used to kill the run
        # (D12: the fixed fallback was designed but never implemented). Prefer the decision's own
        # wording, then the fixed sentence; never the performative alone.
        body = (decision.rationale or "").strip() or "Accept the server's proposed adjustment."
    return f"Accept. {body}".strip()


def _agreed_values_line(
    filled: Mapping[str, object],
    *,
    baseline: Mapping[str, object] | None,
) -> str:
    """Render the Task-T values the accept changes, as one deterministic sentence group."""
    parts: list[str] = []
    target = filled.get("guaranteedThroughputTarget")
    if isinstance(target, str) and target.strip():
        baseline_target = normalize_text((baseline or {}).get("guaranteedThroughputTarget"))
        # The baseline is what the server rejected; repeating it as the agreed value is worse
        # than naming nothing.
        if normalize_text(target) != baseline_target:
            parts.append(f"Rate guarantee target: {target.strip()}.")
    for name, label in (
        ("region", "Area"),
        ("siteList", "Site list"),
        ("backgroundEvent", "Background event"),
    ):
        value = filled.get(name)
        if not isinstance(value, str) or not value.strip():
            continue
        if baseline is not None and normalize(value) == normalize(baseline.get(name, "")):
            continue
        parts.append(f"{label}: {value.strip()}.")
    return " ".join(parts)


def _reject_text(kind: NegotiationKind, propose_content: str, decision: NegotiationDecision) -> str:
    """Render the natural-language input of a reject; information rejects itemize every item."""
    rationale = decision.rationale or "The requested information cannot be provided."
    if kind is not NegotiationKind.INFORMATION:
        return f"Reject. {rationale}"
    match = _MISSING_ITEMS_PATTERN.search(propose_content)
    items = [item.strip() for item in match.group(1).split(",")] if match else []
    items = [item for item in items if item] or ["requested information"]
    return "Reject. " + " ".join(f"{item}: {rationale}" for item in items)


#: Separator of the name and text parts of one report signature.
_REPORT_SIGNATURE_SEPARATOR: Final[str] = "\x00"


def _artifact_report_signature(artifact: Mapping[str, object]) -> str | None:
    """Return the signature of one report artifact, ``None`` when it is not the report."""
    name = artifact.get("name")
    name_text = name if isinstance(name, str) else ""
    metadata = artifact.get("metadata")
    is_report = "report" in name_text.lower() or (
        isinstance(metadata, Mapping) and TASK_T_EXTENSION_URI in metadata
    )
    if not is_report:
        return None
    parts = artifact.get("parts")
    texts = (
        [
            part["text"]
            for part in parts
            if isinstance(part, Mapping) and isinstance(part.get("text"), str)
        ]
        if isinstance(parts, list)
        else []
    )
    return f"{name_text}{_REPORT_SIGNATURE_SEPARATOR}{' '.join(texts)}"


def _event_report_signatures(event: Mapping[str, object]) -> set[str]:
    """Return the signatures of the report artifacts one event carries.

    A report arrives either as a standalone ``artifactUpdate`` push or embedded in a ``task``
    document: a blocking ``message:send`` returns the Task with its artifacts, so the reply never
    becomes an artifact event. The report text is part of the signature because a server that
    keeps the Task ``WORKING`` rewrites the same artifact in place; an unchanged report belongs to
    an earlier phase.
    """
    if event.get("kind") == "artifact":
        name = event.get("name")
        metadata = event.get("metadata")
        is_report = (isinstance(name, str) and "report" in name.lower()) or (
            isinstance(metadata, Mapping) and TASK_T_EXTENSION_URI in metadata
        )
        if not is_report:
            return set()
        text = event.get("text")
        name_text = name if isinstance(name, str) else ""
        body_text = text if isinstance(text, str) else ""
        return {f"{name_text}{_REPORT_SIGNATURE_SEPARATOR}{body_text}"}
    if event.get("kind") != "status":
        return set()
    task = event.get("task")
    if not isinstance(task, Mapping):
        return set()
    artifacts = task.get("artifacts")
    if not isinstance(artifacts, list):
        return set()
    signatures = {
        signature
        for artifact in artifacts
        if isinstance(artifact, Mapping)
        for signature in [_artifact_report_signature(artifact)]
        if signature is not None
    }
    return signatures


def _final_state(
    batch: list[dict[str, object]],
    *,
    message_ends_flow: bool = True,
    previous_events: Sequence[Mapping[str, object]] = (),
) -> str:
    """Derive the terminal state from one send phase's events.

    Only the last send phase may terminate the flow: scanning every accumulated event would let a
    prior round's ``Propose`` look like the end message after a webhook phase stops at the report
    artifact. A plain non-negotiation message (or the explicit end text) is the negotiation-end
    signal; a negotiation message is not.

    ``message_ends_flow=False`` keeps the explicit end text as an end signal but treats every
    other plain message as an observation. A direct vendor hop answers a request with a standalone
    ROLE_AGENT message even while its Task keeps working, so that message must not end the run.

    A report embedded in a ``task`` reply counts only when it differs from the report an earlier
    phase already carried: a blocking reply returns the whole Task, including the report of the
    phase before it, and counting that unchanged copy would end a Modify before it ran.

    A downstream ``COMPLETED`` is not automatically a success: the vendor EMS reports a refused
    request with ``TASK_STATE_COMPLETED`` plus an error sentence (W-PURE-3). Such an artifact-less
    completion is classified ``task_failed`` so the outer Task and the UI never claim success.
    """
    prior_reports = {
        signature
        for event in previous_events
        for signature in _event_report_signatures(event)
    }
    report_seen = False
    artifact_seen = any(
        event.get("kind") == "artifact" or _event_report_signatures(event) for event in batch
    )
    for event in reversed(batch):
        if event.get("kind") == "artifact":
            report_seen = True
            continue
        if event.get("kind") == "message":
            text = event.get("text")
            metadata = event.get("metadata")
            if text == END_MESSAGE_TEXT:
                return FINAL_STATE_NEGOTIATION_ENDED
            if not message_ends_flow:
                # A direct vendor hop answers with a standalone message while its Task is still
                # working; only a Task state (or the explicit end text) ends that flow.
                continue
            if isinstance(metadata, Mapping) and is_negotiation_message(metadata_to_dict(metadata)):
                continue
            return FINAL_STATE_NEGOTIATION_ENDED
        if event.get("kind") != "status":
            continue
        if _event_report_signatures(event) - prior_reports:
            report_seen = True
        state = event.get("state")
        if state == TaskState.Name(TaskState.TASK_STATE_COMPLETED):
            if _reports_failed_completion(event, artifact_seen=artifact_seen):
                return FINAL_STATE_TASK_FAILED
            return FINAL_STATE_TASK_COMPLETED
        if state == TaskState.Name(TaskState.TASK_STATE_REJECTED):
            return FINAL_STATE_TASK_REJECTED
        if state in TERMINAL_TASK_STATE_NAMES:
            return FINAL_STATE_TASK_FAILED
    return FINAL_STATE_INCOMPLETE if not report_seen else FINAL_STATE_TASK_COMPLETED


def _reports_failed_completion(event: Mapping[str, object], *, artifact_seen: bool) -> bool:
    """Whether one ``COMPLETED`` status actually reports a refused request.

    The vendor EMS expresses "I cannot do this" with ``TASK_STATE_COMPLETED`` and an error sentence
    rather than ``FAILED``. A completed Task that published an artifact produced a result, so only
    an artifact-less completion whose status text carries a refusal phrase is downgraded. Everything
    else keeps the protocol state the downstream sent.
    """
    if artifact_seen:
        return False
    return reports_failed_completion(event.get("text"))
