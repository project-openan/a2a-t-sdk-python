"""Request construction of the A2A client flow."""


import asyncio
import logging
import re
import uuid
from collections.abc import Callable, Mapping

from a2a.client.client import ClientCallContext
from a2a.types import (
    Role,
    SendMessageRequest,
)
from a2a_t.core.metadata import (
    NEGOTIATION_CONTEXT_METADATA_KEY,
    NEGOTIATION_T_EXTENSION_URI,
    TASK_T_EXTENSION_URI,
    MetadataContent,
    NegotiationContext,
    NegotiationPerformative,
)
from a2a_t.core.standard_templates import (
    NEGOTIATION_ABORT_URI,
)
from a2a_t.negotiation.content import (
    NegotiationEndingData,
)
from data_model.messages import (
    negotiation_context_metadata,
)
from data_model.negotiation_kind import (
    NegotiationKind,
)
from data_model.target_grammar import find_segments, normalize_text
from data_model.models import (
    NegotiationAreaOption,
    NegotiationDecision,
    NegotiationOptions,
    NegotiationProposeView,
)
from data_model.task_schema import TASK_PARAM_SCHEMA
from infra.tracing.trace import (
    PHASE_NEGOTIATION,
    TraceRecorder,
    current_trace,
    trace_stage,
)

from ossagent.negotiation.domain.context import current_decision_basis
from ossagent.negotiation.domain.grounding import UngroundedValue, find_ungrounded, grounding_reask_text
from ossagent.negotiation.ports import NegotiationDecisionProvider
from ossagent.a2a.a2at_client.protocol.constants import (
    _ACCEPT_REJECT_TEMPLATE_URI_BY_KIND,
    _CONTEXT_HEADING_PATTERN,
)
from ossagent.a2a.a2at_client.flow.events import _require_prompt_text
from ossagent.a2a.a2at_client.flow.models import RATE_TARGET_FIELD, PromptClient
from ossagent.a2a.a2at_client.protocol.vendor_negotiation import (
    _accept_text,
    _prefer_the_agreed_target,
    _reject_text,
    _typed_accept_content,
)

_LOGGER = logging.getLogger("ran_energy_saving.client_flow")

def _build_message_request(
    *,
    metadata: Mapping[str, object],
    label: str,
    context_id: str | None = None,
    task_id: str | None = None,
) -> SendMessageRequest:
    """Build one user-role A2A message request with an optional metadata map.

    ``task_id`` turns the request into a real A2A continuation of the named Task; without it the
    server creates a new Task.
    """
    request = SendMessageRequest()
    request.message.message_id = str(uuid.uuid4())
    request.message.role = Role.ROLE_USER
    request.message.parts.add().text = label
    if context_id:
        request.message.context_id = context_id
    if task_id:
        request.message.task_id = task_id
    for key, value in metadata.items():
        if value is not None:
            # The bundled protobuf stubs do not model the dynamic Struct mapping.
            request.message.metadata[key] = value  # ty: ignore[invalid-assignment]
    return request


def _sdk_traceparent(enabled: bool) -> str:
    """Return the sample workflow traceparent when ``both`` mode owns the SDK spans."""
    if not enabled:
        return ""
    # Read through the module so tests can patch ``client_flow.current_traceparent``.
    from ossagent.a2a.a2at_client.flow import client_flow

    return client_flow.current_traceparent()


def _call_context(
    extension_uris: tuple[str, ...],
    timeout: float,
    *,
    traceparent: str = "",
) -> ClientCallContext:
    """Build the call context carrying the ``A2A-Extensions`` header and the request budget.

    The SDK applies ``timeout`` to the HTTP request of every send (``get_http_args`` builds an
    ``httpx.Timeout`` from it), so the configured budget wins over the httpx client default.
    ``traceparent`` is the caller trace the SDK's client entry span should join; the SDK reads it
    from ``service_parameters`` and replaces it with its own entry span before sending. Build a
    fresh context per request: the SDK mutates this mapping in place.
    """
    service_parameters = {"A2A-Extensions": ",".join(sorted(set(extension_uris)))}
    if traceparent:
        service_parameters["traceparent"] = traceparent
    return ClientCallContext(timeout=timeout, service_parameters=service_parameters)


def _negotiation_request(
    *,
    prompt_client: PromptClient,
    content: MetadataContent,
    label: str,
    context_id: str,
    session: NegotiationContext,
    call_timeout_seconds: float,
    extra_metadata: Mapping[str, object] | None = None,
    task_id: str | None = None,
    sdk_trace: bool = False,
) -> tuple[SendMessageRequest, ClientCallContext]:
    """Build one negotiation response request from generated protocol content."""
    metadata = {key: value for key, value in content.build_metadata_content().items() if value is not None}
    # The negotiation id is the server's own handle for the negotiation and differs from the
    # context id. The vendor EMS rejects a reply that carries the context id in its place with
    # ``negotiation id missing or mismatched``; the context id still travels in ``contextId``.
    # A continuing negotiation may also start a new negotiation id on the same context id.
    metadata[NEGOTIATION_CONTEXT_METADATA_KEY] = negotiation_context_metadata(
        NegotiationContext(
            id=session.id or context_id,
            round=session.round,
            max_rounds=session.max_rounds,
            performative=session.performative,
        )
    )
    if extra_metadata:
        metadata.update(extra_metadata)
    request = _build_message_request(
        metadata=metadata,
        label=label,
        context_id=context_id,
        task_id=task_id,
    )
    return request, _call_context(
        (TASK_T_EXTENSION_URI, NEGOTIATION_T_EXTENSION_URI),
        call_timeout_seconds,
        traceparent=_sdk_traceparent(sdk_trace),
    )


def _accept_filled_values(
    kind: NegotiationKind,
    decision: NegotiationDecision,
    baseline: Mapping[str, object] | None,
    intent_fields: Mapping[str, object] | None,
    *,
    dropped: list[str] | None = None,
) -> dict[str, object]:
    """Merge the operator-derived baseline and the decision into the agreed Task-T parameters.

    The baseline is the initial Task-T extraction; the intent layer fills what the extraction did
    not provide. The decision may add or change a value, but the grounding verifier decides
    whether that change is allowed. There is no configured fallback and no default operation type:
    an absent value stays absent and the verifier blocks the ACCEPT.

    A target is normalized to the canonical ``{HH:MM-HH:MM,NMbps}`` form rather than validated
    against one notation. The old tilde-only filter dropped the hyphen/colon form the English slot
    overlay and the vendor Task-T use, and did so without a trace; a value that still cannot be
    parsed is now recorded in ``dropped`` so the caller can surface it.
    """
    del kind
    filled: dict[str, object] = {}
    for source in (intent_fields or {}, baseline or {}):
        for key, value in source.items():
            if value is not None and not (isinstance(value, str) and not value.strip()):
                filled[key] = value
    allowed = TASK_PARAM_SCHEMA.get("properties")
    if isinstance(allowed, Mapping):
        for key, value in (decision.filled_params or {}).items():
            if key not in allowed or value is None:
                _record_dropped(dropped, key, "not a Task-T parameter or empty")
                continue
            if not (isinstance(value, (str, int, float)) and str(value).strip()):
                _record_dropped(dropped, key, "empty value")
                continue
            if key == RATE_TARGET_FIELD:
                normalized = normalize_text(value)
                if normalized is None:
                    _record_dropped(dropped, key, "not a time-segmented target")
                    continue
                filled[key] = normalized
                continue
            filled[key] = value
    target = filled.get(RATE_TARGET_FIELD)
    if isinstance(target, str):
        normalized = normalize_text(target)
        if normalized is None:
            _record_dropped(dropped, RATE_TARGET_FIELD, "baseline target is not time-segmented")
            filled.pop(RATE_TARGET_FIELD, None)
        else:
            filled[RATE_TARGET_FIELD] = normalized
    return filled


def _record_dropped(dropped: list[str] | None, field: str, reason: str) -> None:
    """Record one silently-dropped accept value so the caller can trace it."""
    _LOGGER.warning("accept value dropped: %s (%s)", field, reason)
    if dropped is not None:
        dropped.append(f"{field}: {reason}")


def _merge_operator_answer(
    filled: dict[str, object],
    propose: NegotiationProposeView,
    text: str,
    *,
    structured: Mapping[str, object] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Map one operator answer onto the Task-T fields the server asked for.

    The page sends one text, not structured params. This deterministic bridge is only for the
    local demo hop, whose accept carries a refilled Task-T: take a value the server itself offered
    (``propose.options``) or a canonical time-segmented target from the text. It never guesses a
    network fact; when nothing matches, the caller falls back to the SDK from-text extraction.

    ``structured`` is the decision's own ``filled_params``. A structured value is authoritative:
    the bridge must not replace it with something it read out of the decision's prose. That is how
    an accepted ``A2ATestRegion`` used to become ``Region A`` merely because the rationale
    explained the placeholder.
    """
    answer = (text or "").strip()
    if not answer:
        return filled, {}
    fields: dict[str, object] = {}
    options = propose.options
    if options is not None:
        match = _match_area_option(options, answer)
        if match is not None:
            fields[options.field] = match.value
    target = normalize_text(answer)
    properties = TASK_PARAM_SCHEMA.get("properties")
    if target is not None and isinstance(properties, Mapping) and RATE_TARGET_FIELD in properties:
        fields[RATE_TARGET_FIELD] = target
    for key in list(fields):
        if _has_structured_value(structured, key):
            del fields[key]
    return {**filled, **fields}, fields


def _has_structured_value(structured: Mapping[str, object] | None, key: str) -> bool:
    """Return whether the decision already supplied a non-empty value for ``key``."""
    if not structured:
        return False
    value = structured.get(key)
    if value is None:
        return False
    return not (isinstance(value, str) and not value.strip())


def _match_area_option(
    options: NegotiationOptions,
    text: str,
) -> NegotiationAreaOption | None:
    """Return the server option the operator named, exact match first, whole-word second.

    Containment is bounded at ASCII alphanumerics rather than by ``\\w``: a form may end a longer
    identifier (``Region A`` inside ``region A2ATestRegion``) and must not be read as a choice.
    CJK text is not an ASCII word character, so a Chinese label still matches inside a sentence.
    """
    answer = text.casefold().strip()
    contained: NegotiationAreaOption | None = None
    for option in options.options:
        for form in (option.value, *option.labels.values(), *option.aliases):
            if not isinstance(form, str) or not form.strip():
                continue
            folded = form.casefold().strip()
            if folded == answer:
                return option
            if contained is None and _named_as_a_whole(folded, answer):
                contained = option
    return contained


def _named_as_a_whole(form: str, answer: str) -> bool:
    """Return whether ``form`` appears in ``answer`` not as part of a longer ASCII token."""
    return re.search(rf"(?<![0-9a-z]){re.escape(form)}(?![0-9a-z])", answer) is not None


def _requires_auto_verification(provider: NegotiationDecisionProvider) -> bool:
    """Return whether this provider's ACCEPT is an automatic decision that must be verified.

    Manual and confirm providers return the operator's submitted decision, and only an automatic
    ADK decision is verified. A provider declares this itself, so the flow never imports a
    concrete adapter to recognise it.
    """
    return getattr(provider, "requires_grounding", False) is True


async def _ensure_grounded_decision(
    provider: NegotiationDecisionProvider,
    decision: NegotiationDecision,
    propose: NegotiationProposeView,
    session: NegotiationContext,
    *,
    kind: NegotiationKind,
    baseline: Mapping[str, object],
    intent_fields: Mapping[str, object] | None,
    carries_task_t: bool,
    reasked: set[tuple[str, int]],
    trace_sink: Callable[[dict[str, object]], None] | None,
) -> tuple[NegotiationDecision | None, list[UngroundedValue]]:
    """Return a grounded decision, or ``None`` and the values that could not be grounded.

    Only values that actually travel are judged. An information accept carries the values in its
    text; a target/feasibility accept on the real EMS carries no Task-T at all and only agrees with
    the server's proposal, so there is nothing to ground. The local demo server does carry the
    refilled Task-T, and then the changed values are checked.

    One corrective decision turn per negotiation round is allowed. The corrective turn shows the
    model the server proposal and its options again and states the grounding rule; if the model
    still returns an ungrounded ACCEPT, the flow refuses to send it.
    """
    if decision.action != "accept" or not _requires_auto_verification(provider):
        return decision, []
    if kind is not NegotiationKind.INFORMATION and not carries_task_t:
        return decision, []
    if kind is NegotiationKind.INFORMATION and not decision.filled_params:
        return None, [
            UngroundedValue("information", "", "accept does not answer the requested items")
        ]
    # The case's frozen principles and conditions are a legitimate value source: an information
    # reply may name a region the case conditions state even when the request does not.
    basis = current_decision_basis()
    basis_text = (
        "\n".join(
            part
            for part in (basis.principles, basis.client_conditions)
            if part and part.strip()
        )
        if basis is not None
        else ""
    )
    filled = _accept_filled_values(kind, decision, baseline, intent_fields)
    ungrounded = _ungrounded_values(
        filled,
        baseline=baseline,
        intent_fields=intent_fields,
        propose=propose,
        basis=basis_text,
    )
    if not ungrounded:
        return decision, []
    key = (propose.negotiation_id, session.round)
    if key in reasked:
        return None, ungrounded
    reasked.add(key)
    if trace_sink is not None:
        recorder = TraceRecorder(current_trace().run_id or "", id_prefix="grounding")
        span = recorder.emit(
            kind="decision_reask",
            phase=PHASE_NEGOTIATION,
            title="Decision ungrounded; asking the model again",
            actor="client",
            side="client",
            direction="internal",
            round=session.round,
            context_id=propose.context_id,
            detail={
                "fields": [item.field for item in ungrounded],
                "values": {item.field: item.value for item in ungrounded},
            },
        )
        trace_sink(span.to_dict())
    corrected = propose.model_copy(update={"content": grounding_reask_text(propose, ungrounded)})
    corrected_decision = await provider.respond(corrected, session)
    if corrected_decision.action != "accept":
        return corrected_decision, []
    if kind is NegotiationKind.INFORMATION and not corrected_decision.filled_params:
        return None, [
            UngroundedValue("information", "", "accept does not answer the requested items")
        ]
    filled = _accept_filled_values(kind, corrected_decision, baseline, intent_fields)
    still_ungrounded = _ungrounded_values(
        filled,
        baseline=baseline,
        intent_fields=intent_fields,
        # Verify against the real server proposal, not our corrective instruction: the reask text
        # repeats the ungrounded value and must never become its own grounding source.
        propose=propose,
        basis=basis_text,
    )
    if still_ungrounded:
        return None, still_ungrounded
    return corrected_decision, []


def _ungrounded_values(
    filled: Mapping[str, object],
    *,
    baseline: Mapping[str, object],
    intent_fields: Mapping[str, object] | None,
    propose: NegotiationProposeView,
    basis: str = "",
) -> list[UngroundedValue]:
    """Run the grounding verifier with the flow's value shapes."""
    return find_ungrounded(
        filled,
        baseline=baseline,
        intent=intent_fields or {},
        propose=propose,
        basis=basis,
    )


def _ensure_agreed_target(task_text: str, filled: Mapping[str, object]) -> str:
    """Keep the agreed throughput target in a refilled Task-T prompt that dropped it.

    The refill is a model call even though the accepted value is already known. A live model can
    render the template without the negotiated target (typically by leaving the Task Context
    section empty), and the server then rejects the accept for the very value the client supplied.
    Every time segment of the agreed target must appear in the prompt; when one is missing, the
    target is written into the Task Context section per the template layout.

    Args:
        task_text: prompt rendered from the accepted Task-T parameters.
        filled: merged Task-T parameters the accept carries.

    Returns:
        The prompt unchanged when it already carries every segment, otherwise the repaired prompt.
    """
    target = filled.get("guaranteedThroughputTarget")
    if not isinstance(target, str) or not target.strip():
        return task_text
    segments = find_segments(target)
    if not segments:
        return task_text
    rendered = {(segment.start, segment.end, segment.rate_mbps) for segment in find_segments(task_text)}
    if all((segment.start, segment.end, segment.rate_mbps) in rendered for segment in segments):
        return task_text
    _LOGGER.warning("the refilled Task-T prompt dropped the agreed throughput target; writing it into the task context")
    heading = _CONTEXT_HEADING_PATTERN.search(task_text)
    if heading is None:
        return f"{task_text.rstrip()}\n\n{target}\n"
    start = heading.end()
    following = re.search(r"^##\s", task_text[start:], re.MULTILINE)
    end = start + following.start() if following is not None else len(task_text)
    existing = task_text[start:end].strip()
    body = f"\n\n{existing}\n\n{target}\n\n" if existing else f"\n\n{target}\n\n"
    return f"{task_text[:start]}{body}{task_text[end:]}"


async def _build_accept_request(
    *,
    prompt_client: PromptClient,
    decision: NegotiationDecision,
    kind: NegotiationKind,
    session: NegotiationContext,
    propose: NegotiationProposeView,
    context_id: str,
    label: str,
    task_template_uri: str,
    baseline: Mapping[str, object] | None,
    intent_fields: Mapping[str, object] | None,
    call_timeout_seconds: float,
    single_extension_per_message: bool,
    task_id: str | None = None,
    dropped: list[str] | None = None,
    sdk_trace: bool = False,
) -> tuple[SendMessageRequest, ClientCallContext]:
    """Refill the Task-T prompt and generate the Negotiation-T accept of the proposal type.

    The accept content is built from typed data and rendered deterministically (the SDK
    ``generate_accept_from_data`` path). The old from-text path ran the client's own accept text
    through an LLM extraction; a degenerate text made the extraction return an empty required
    field, which the SDK classifies as a non-retryable failure and which aborted live runs. The
    from-text path stays only as a fallback for content this flow cannot type.
    """
    filled = _accept_filled_values(kind, decision, baseline, intent_fields, dropped=dropped)
    # The interactive page sends one operator text, not structured params. On the local demo hop
    # the accept must also carry an agreed Task-T, so map the answer onto the fields the server
    # itself offered (or a canonical target the operator typed); never invent a value.
    operator_fields: dict[str, object] = {}
    if kind is NegotiationKind.INFORMATION and not single_extension_per_message:
        filled, operator_fields = _merge_operator_answer(
            filled,
            propose,
            decision.rationale,
            structured=decision.filled_params,
        )
    agreed_target = _prefer_the_agreed_target(kind, filled, decision, propose, baseline)
    task_content = None
    task_text = ""
    if not single_extension_per_message:
        # Only the local demo server reads a refilled Task-T from the accept. The real EMS rejects
        # a second ``-T`` key, so it never receives one; generating it there was a pure LLM call
        # whose result was discarded (and whose failure could abort a valid accept).
        answer_text = (decision.rationale or "").strip()
        if (
            kind is NegotiationKind.INFORMATION
            and answer_text
            and not operator_fields
            and not decision.filled_params
        ):
            # The deterministic mapping found no field. The SDK's own from-text extraction is the
            # single fallback; it is not the decision model parser.
            try:
                with trace_stage("task_t_operator_text"):
                    task_content = await asyncio.to_thread(
                        prompt_client.generate_task_prompt_from_text,
                        answer_text,
                        task_template_uri,
                    )
            except Exception as exc:  # noqa: BLE001 - fall back to the baseline refill
                _LOGGER.warning("operator-text Task-T fallback failed: %s", exc)
        if task_content is None:
            with trace_stage("task_t_slot_extraction_refill"):
                task_content = await asyncio.to_thread(
                    prompt_client.generate_task_prompt_from_data_with_schema,
                    filled,
                    TASK_PARAM_SCHEMA,
                    task_template_uri,
                )
        task_text = _ensure_agreed_target(
            _require_prompt_text(task_content, "the refilled Task-T prompt"), filled
        )

    accept_context = session.with_performative(NegotiationPerformative.ACCEPT)
    template_uri = _ACCEPT_REJECT_TEMPLATE_URI_BY_KIND[kind.value]
    accept_decision = decision
    if operator_fields:
        # The accept text names the same value the refilled Task-T carries. The structured
        # decision stays authoritative: the operator-answer bridge only fills what it omitted.
        accept_decision = decision.model_copy(
            update={"filled_params": {**operator_fields, **(decision.filled_params or {})}}
        )
    typed = _typed_accept_content(
        kind,
        filled,
        accept_decision,
        baseline,
        agreed_target,
    )
    if typed is not None:
        content = await asyncio.to_thread(
            prompt_client.generate_negotiation_accept_prompt_from_data,
            NegotiationEndingData(accept_context, typed),
            template_uri,
        )
    else:
        accept_text = _accept_text(kind, filled, accept_decision, baseline=baseline)
        with trace_stage("negotiation_accept_extraction"):
            content = await asyncio.to_thread(
                prompt_client.generate_negotiation_accept_prompt_from_text,
                accept_text,
                accept_context,
                template_uri,
            )
    # The real EMS rejects a message whose metadata holds more than one ``-T`` extension key, so
    # the EMS path sends the accept with the negotiation key only; the local demo server reads the
    # refilled Task-T prompt from the accept message and keeps receiving it.
    metadata = None if task_content is None else {
        task_content.extension_uri or TASK_T_EXTENSION_URI: task_text
    }
    return _negotiation_request(
        prompt_client=prompt_client,
        content=content,
        label=label,
        context_id=context_id,
        session=accept_context,
        call_timeout_seconds=call_timeout_seconds,
        extra_metadata=metadata,
        task_id=task_id,
        sdk_trace=sdk_trace,
    )


async def _build_terminal_request(
    *,
    prompt_client: PromptClient,
    decision: NegotiationDecision,
    kind: NegotiationKind,
    session: NegotiationContext,
    context_id: str,
    label: str,
    propose_content: str,
    performative: NegotiationPerformative,
    call_timeout_seconds: float,
    task_id: str | None = None,
    sdk_trace: bool = False,
) -> tuple[SendMessageRequest, ClientCallContext]:
    """Generate a terminal reject or abort message (no new Task is created)."""
    terminal_context = session.with_performative(performative)
    if performative is NegotiationPerformative.REJECT:
        text = _reject_text(kind, propose_content, decision)
        with trace_stage("negotiation_reject_extraction"):
            content = await asyncio.to_thread(
                prompt_client.generate_negotiation_reject_prompt_from_text,
                text,
                terminal_context,
                _ACCEPT_REJECT_TEMPLATE_URI_BY_KIND[kind.value],
            )
    else:
        text = decision.rationale or "The client aborted the negotiation."
        with trace_stage("negotiation_abort_extraction"):
            content = await asyncio.to_thread(
                prompt_client.generate_negotiation_abort_prompt_from_text,
                text,
                terminal_context,
                NEGOTIATION_ABORT_URI,
            )
    return _negotiation_request(
        prompt_client=prompt_client,
        content=content,
        label=label,
        context_id=context_id,
        session=terminal_context,
        call_timeout_seconds=call_timeout_seconds,
        task_id=task_id,
        sdk_trace=sdk_trace,
    )


