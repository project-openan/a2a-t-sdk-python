"""Run one complete A2A client flow (moved from :mod:`ossagent.a2a.a2at_client.flow.client_flow`)."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from types import SimpleNamespace
from typing import Any

from a2a.client.client import ClientCallContext
from a2a.types import SendMessageRequest
from a2a_t.core.errors.exceptions import PromptGenerationError
from a2a_t.core.metadata import (
    NEGOTIATION_CONTEXT_METADATA_KEY,
    NEGOTIATION_T_EXTENSION_URI,
    TASK_T_EXTENSION_URI,
    TEMPLATE_URI_METADATA_KEY,
    NegotiationContext,
    NegotiationPerformative,
)
from data_model.messages import (
    SAMPLE_PHASE_METADATA_KEY,
    SAMPLE_PHASE_MODIFY,
    TASK_TEMPLATE_URI,
    metadata_to_dict,
)
from data_model.negotiation_kind import NegotiationKind
from data_model.target_grammar import normalize_text
from infra.logging_setup import log_context
from data_model.models import NegotiationDecision, NegotiationProposeView
from data_model.run_constants import (
    FINAL_STATE_DECISION_UNGROUNDED,
    FINAL_STATE_INPUT_INVALID,
    FINAL_STATE_INTENT_NOT_CONFIRMED,
    FINAL_STATE_NEGOTIATION_ABORTED,
    FINAL_STATE_NEGOTIATION_ENDED,
    LANGUAGE_ZH,
    RUN_MODE_CREATE,
    RUN_MODE_MODIFY,
)
from data_model.run_source import now_iso
from infra.tracing.trace import (
    PHASE_NEGOTIATION,
    PHASE_RESOLUTION,
    PHASE_TASK_MODIFY,
    PHASE_TASK_PROMPT,
    PHASE_TASK_VALIDATION,
    TraceRecorder,
    current_trace,
    elapsed_ms,
    emit_activity,
    infer_decision_phase,
    producer_span_id,
    trace_stage,
)

from ossagent.negotiation.domain.grounding import UngroundedValue
from ossagent.negotiation.domain.policy import ClientPolicy, apply_automated_decision
from ossagent.negotiation.ports import DecisionTimeoutError, NegotiationDecisionProvider
from ossagent.a2a.a2at_client.protocol.constants import (
    _ERROR_DECISION_WAIT,
    _ERROR_NO_PROPOSE,
    _ERROR_NO_SESSION,
    DEFAULT_CALL_TIMEOUT_SECONDS,
    DEFAULT_MAX_EXCHANGES,
    TASK_MODIFY_LABEL,
    TASK_REQUEST_LABEL,
)
from ossagent.a2a.a2at_client.flow.events import (
    _context_id_of,
    _find_negotiation_message,
    _request_with_context,
    _require_prompt_text,
    _set_current_task_t,
    _string_field,
    _task_id_of,
    _vendor_negotiation_session,
)
from ossagent.a2a.a2at_client.flow.models import (
    RATE_TARGET_FIELD,
    ClientFlowError,
    ClientFlowResult,
    ClientTransport,
    CorrectionProvider,
    CorrectionRequest,
    DecisionMadeCallback,
    PromptClient,
    TaskValidation,
    _attempt_title,
    _generation_task_validation,
    _merge_initial_filled,
    _resolve_intent_fields,
)
from ossagent.a2a.a2at_client.flow.requests import (
    _build_accept_request,
    _build_message_request,
    _build_terminal_request,
    _call_context,
    _ensure_grounded_decision,
    _requires_auto_verification,
    _sdk_traceparent,
)
from ossagent.a2a.a2at_client.flow.result import fill_result as _fill_result
from ossagent.a2a.a2at_client.protocol.vendor_negotiation import (
    _final_state,
    _propose_view,
    _read_vendor_frame,
    _resolve_propose_template,
)
from ossagent.a2a.a2at_client.protocol.task_t_readback import read_task_t_fields

_LOGGER = logging.getLogger("ran_energy_saving.client_flow")


async def run_client_flow(
    *,
    prompt_client: PromptClient,
    transport: ClientTransport,
    user_request: str,
    provider: NegotiationDecisionProvider,
    label: str = TASK_REQUEST_LABEL,
    task_template_uri: str = TASK_TEMPLATE_URI,
    language: str = LANGUAGE_ZH,
    intent_fields: Mapping[str, object] | Awaitable[Mapping[str, object]] | None = None,
    max_exchanges: int = DEFAULT_MAX_EXCHANGES,
    call_timeout_seconds: float = DEFAULT_CALL_TIMEOUT_SECONDS,
    event_sink: Callable[[dict[str, object]], None] | None = None,
    on_decision_requested: Callable[[NegotiationProposeView, NegotiationContext], None] | None = None,
    on_decision_made: DecisionMadeCallback | None = None,
    on_intent_ready: Callable[[str], Awaitable[bool]] | None = None,
    trace_sink: Callable[[dict[str, object]], None] | None = None,
    conversation_context: str | None = None,
    single_extension_per_message: bool = False,
    infer_missing_negotiation_kind: bool = False,
    client_policy: ClientPolicy | None = None,
    apply_client_policy: bool = True,
    run_mode: str = RUN_MODE_CREATE,
    target_task_id: str | None = None,
    target_context_id: str | None = None,
    prepared_task_t: str | None = None,
    prepared_filled: Mapping[str, object] | None = None,
    correction: CorrectionProvider | None = None,
    sdk_trace: bool = False,
) -> ClientFlowResult:
    """Run one complete client flow: initial Task-T, multi-round negotiation, task or end.

    Args:
        prompt_client: A2A-T SDK client facade (or a test double).
        transport: SSE or webhook transport.
        user_request: Natural-language task request.
        provider: Negotiation decision provider.
        label: Short text part of every message.
        task_template_uri: Task-T template the initial and accept prompts address.
        language: Process-level language of the refilled Task-T values.
        intent_fields: Business values parsed from the request by the intent layer, keyed by their
            Task-T parameter name. They are the base of an accept refill; a decision's
            ``filled_params`` overrides them. ``None`` means the run has no intent layer. An
            awaitable is also accepted so the runtime can overlap the intent read with Task-T
            generation; it is resolved once, after the prompt is rendered.
        max_exchanges: Backstop on the number of client sends.
        call_timeout_seconds: HTTP budget of every send, carried in ``ClientCallContext.timeout``.
            It must outlast a live-mode server gate that performs several LLM calls before it
            emits any event.
        event_sink: Optional observer invoked for every normalized event. The SSE and webhook
            transports forward each event as it arrives; a transport without a ``set_event_sink``
            hook has its returned batch forwarded instead, so the observer sees every event exactly
            once.
        on_decision_requested: Optional observer invoked immediately before the provider is asked
            for a decision, carrying the proposal view and its negotiation session (the Web UI
            uses it to display the manual decision form).
        on_decision_made: Optional observer invoked immediately after the provider returns, before
            the response is built or sent. It lets the Web UI and the transcript record a decision
            causally, i.e. before the task events it causes.
        on_intent_ready: Optional async approval gate invoked with the rendered Task-T before the
            initial message is sent. Returning ``False`` ends the run before any task is created.
        trace_sink: Optional observer of synthetic trace spans (``task_prompt_rendered``,
            ``message_sent``, ``decision_requested``, ``decision_made``). Protocol events keep using
            ``event_sink``; the two streams share the Web UI sequence numbering.
        conversation_context: Optional recent-turn block prepended to the natural-language request
            before Task-T generation, so a follow-up can refer to an earlier run. The wire prompt
            still contains only the current request plus this delimited context.
        single_extension_per_message: When true (the real EMS), an accept carries only the
            Negotiation-T key because that server rejects a message with more than one ``-T``
            extension key. The local demo server instead requires the agreed Task-T on the accept,
            so it keeps the default ``False``.
        infer_missing_negotiation_kind: When true (the real EMS), a propose that carries no
            ``templateUri`` is typed from the opening heading of its body. The vendor omits the
            field on the proposal that continues a negotiation; without this the run fails hard.
            A body without a known heading still fails, because guessing the kind would pick the
            wrong decision prompt and reply template.
        client_policy: Client acceptance limits applied to an automatic decision. The flow never
            invents an entity value and never accepts a plan below the configured throughput floor;
            in automatic mode it also accepts a feasible server alternative the model rejected.
            ``None`` means no floor.
        apply_client_policy: Apply ``client_policy`` to an automatic decision. A tester agent run
            passes ``False``: the agent's own conditions are its acceptance ground, so the process
            floor must not rewrite a reject of a feasible alternative. Grounding still runs. The
            default keeps the policy for every non-tester path.
        run_mode: ``create`` starts a new A2A Task; ``modify`` sends the scenario's Modify Task-T
            as the first message so an existing running Task is continued.
        target_task_id: Task the Modify-only run continues; required by ``run_mode="modify"``.
        target_context_id: Context of the target Task; required by ``run_mode="modify"``.
        correction: Optional gate provider. A blocked pre-send validation asks it once for a
            corrected operator request; the run then re-extracts, re-validates and continues in
            the same run. ``None`` keeps the historical behaviour (the blocked run ends with
            ``input_invalid``). A second block is terminal, so a correction can never loop.
        sdk_trace: When true, every ``ClientCallContext`` carries the sample workflow
            ``traceparent`` so the A2A-T SDK's protocol spans join the run trace. The sample
            envelope is unchanged; the flag only applies to A2A-T runs in ``both`` mode.

    Returns:
        The collected events, provider decisions and terminal state.

    Raises:
        ClientFlowError: when the server sends an unanswerable negotiation message or the stream
            exceeds the exchange budget.
    """
    policy = client_policy or ClientPolicy()
    carries_task_t = not single_extension_per_message
    transport_emits_events = False
    if event_sink is not None:
        set_event_sink = getattr(transport, "set_event_sink", None)
        if callable(set_event_sink):
            set_event_sink(event_sink)
            transport_emits_events = True

    def collect(batch: list[dict[str, object]]) -> None:
        """Store one send phase's events and forward them when the transport does not."""
        result.events.extend(batch)
        if event_sink is not None and not transport_emits_events:
            for event in batch:
                event_sink(event)

    recorder = TraceRecorder(current_trace().run_id or "", id_prefix="flow")

    def emit_trace(
        kind: str,
        *,
        phase: str,
        title: str,
        direction: str = "internal",
        round_number: int | None = None,
        context_id: str | None = None,
        detail: Mapping[str, object] | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
        duration_ms: float | None = None,
    ) -> None:
        """Build one synthetic span and forward it to the optional trace sink."""
        if trace_sink is None:
            return
        span = recorder.emit(
            kind=kind,
            phase=phase,
            title=title,
            actor="client",
            side="client",
            direction=direction,
            round=round_number,
            context_id=context_id,
            detail=detail,
            started_at=started_at,
            ended_at=ended_at,
            duration_ms=duration_ms,
        )
        trace_sink(span.to_dict())

    async def send_with_wait_activity(
        request: SendMessageRequest,
        call_context: ClientCallContext,
        *,
        stage: str,
    ) -> list[dict[str, object]]:
        """Send one request while publishing what the page is waiting for."""
        activity_id = producer_span_id("activity")
        emit_activity(
            activity_id=activity_id,
            activity_kind="peer",
            status="running",
            label_key="waitingPeer",
            stage=stage,
            detail={"producer": "client_flow"},
        )
        try:
            return await transport.send(request, call_context)
        finally:
            emit_activity(
                activity_id=activity_id,
                activity_kind="peer",
                status="done",
                label_key="waitingPeer",
                stage=stage,
            )

    def emit_validation(
        validation: TaskValidation,
        prompt_text: str,
        template_uri: str,
        phase: str,
        *,
        attempt: int = 1,
        started_at: str | None = None,
        ended_at: str | None = None,
        duration_ms: float | None = None,
    ) -> None:
        """Publish one pre-send validation result for the timeline and the presentation card.

        The title names the attempt: a blocked gate and the re-render its correction triggers stay
        in the same run and often start in the same millisecond, so a bare verdict title reads as
        if the run rendered after it was blocked. A blocked span also carries the failed
        extraction's own window instead of a zero-length point at emit time.
        """
        emit_trace(
            "task_validation",
            phase=phase,
            title=f"Task-T validation {validation.verdict} · attempt {attempt}",
            started_at=started_at,
            ended_at=ended_at,
            duration_ms=duration_ms,
            detail={
                "verdict": validation.verdict,
                "attempt": attempt,
                "templateUri": template_uri,
                "promptText": prompt_text[:4000],
                "blocking": validation.verdict == "blocked",
                "errors": validation.errors,
                "negotiationKind": (
                    validation.negotiation_kind.value if validation.negotiation_kind is not None else None
                ),
                "durationMs": validation.duration_ms,
                "reason": validation.reason,
                "attempts": validation.attempts,
                "filled": dict(validation.filled),
                **({"source": validation.source} if validation.source else {}),
            },
        )

    def emit_message_sent(
        request: SendMessageRequest,
        *,
        phase: str,
        title: str,
        performative: str,
        round_number: int | None,
        context_id: str | None,
    ) -> None:
        """Emit one outbound ``message_sent`` span for an A2A request."""
        metadata = metadata_to_dict(request.message.metadata)
        template_uri = metadata.get(TEMPLATE_URI_METADATA_KEY)
        label_text = request.message.parts[0].text if request.message.parts else ""
        metadata_keys = sorted(str(key) for key in metadata)
        extension_uri = next(
            (key for key in metadata_keys if "Task-T" in key),
            None,
        )
        negotiation_uri = next(
            (key for key in metadata_keys if "Negotiation-T" in key),
            None,
        )
        # The refilled Task-T is the authoritative record of the values the client actually sent
        # (the accept decision itself carries no filled params). Keep a bounded copy so the wire
        # view can show the structured payload rather than the short text-part label.
        task_t = next(
            (
                value
                for key, value in metadata.items()
                if isinstance(key, str) and "Task-T" in key and isinstance(value, str)
            ),
            None,
        )
        negotiation_t = next(
            (
                value
                for key, value in metadata.items()
                if isinstance(key, str) and "Negotiation-T" in key and isinstance(value, str)
            ),
            None,
        )
        detail: dict[str, object] = {
            "performative": performative,
            "summary": label_text,
            "metadataKeys": metadata_keys,
            "templateUri": template_uri if isinstance(template_uri, str) else None,
            "extensionUri": extension_uri,
            "negotiationUri": negotiation_uri,
            "messageId": getattr(request.message, "message_id", None),
            "taskId": getattr(request.message, "task_id", None),
        }
        if task_t is not None:
            detail["taskT"] = task_t[:4000]
        if negotiation_t is not None:
            detail["negotiationT"] = negotiation_t[:4000]
        # The negotiation context (round, performative, max rounds, id) is metadata of its own;
        # the Exchange tab rebuilds the wire message from this span, and the body alone cannot
        # tell a round-2 counter from a round-1 accept.
        negotiation_context = metadata.get(NEGOTIATION_CONTEXT_METADATA_KEY)
        if isinstance(negotiation_context, Mapping) and negotiation_context:
            detail["negotiationContext"] = dict(negotiation_context)
        sample_phase = metadata.get(SAMPLE_PHASE_METADATA_KEY)
        if isinstance(sample_phase, str) and sample_phase:
            detail["samplePhase"] = sample_phase
        emit_trace(
            "message_sent",
            phase=phase,
            title=title,
            direction="client->server",
            round_number=round_number,
            context_id=context_id or (request.message.context_id or None),
            detail=detail,
        )

    if run_mode not in (RUN_MODE_CREATE, RUN_MODE_MODIFY):
        raise ClientFlowError(f"Unsupported run mode: {run_mode}")
    modify_only = run_mode == RUN_MODE_MODIFY
    if modify_only and (not target_task_id or not target_context_id):
        raise ClientFlowError("A Modify-only run needs both the target Task id and its context id.")
    if not modify_only and (target_task_id or target_context_id):
        raise ClientFlowError("A target Task can only be used by a Modify-only run.")
    resolved_label = TASK_MODIFY_LABEL if modify_only else label
    initial_phase = PHASE_TASK_MODIFY if modify_only else PHASE_TASK_PROMPT
    # The request the run currently executes. A gate block does not end the run: the operator may
    # repair the request and the same run continues, so this text changes at most once.
    request_text = user_request
    attempt = 1
    prepared = bool(prepared_task_t and prepared_task_t.strip())
    prompt_text = ""
    prompt_content: Any = None
    initial_filled: dict[str, object] = {}

    def end_blocked(*, with_target: bool = False) -> ClientFlowResult:
        """End the run before anything is sent, at the gate that blocked it."""
        blocked = ClientFlowResult()
        blocked.final_state = FINAL_STATE_INPUT_INVALID
        _fill_result(blocked, target_context_id if (with_target and modify_only) else None)
        return blocked

    async def accept_correction(validation: TaskValidation, blocked_prompt: str) -> bool:
        """Ask the correction provider once; record the hand-off and continue the same run.

        Returns ``False`` when no usable correction exists, so the caller ends the run blocked.
        The correction is deliberately single-shot: a request that is blocked again is terminal,
        which keeps a correction from looping and matches the operator contract.
        """
        nonlocal request_text, prepared, attempt
        if correction is None or attempt > 1:
            return False
        request = CorrectionRequest(
            user_request=request_text,
            attempt=attempt,
            verdict=validation.verdict,
            reason=str(validation.reason or ""),
            slot_errors=tuple(dict(error) for error in validation.errors),
            prompt_text=blocked_prompt[:4000],
        )
        try:
            corrected = await correction(request)
        except Exception as exc:  # noqa: BLE001 - a failed operator hand-off keeps the block
            _LOGGER.warning("correction provider failed; keeping the blocked request: %s", exc)
            return False
        text = corrected.strip() if isinstance(corrected, str) else ""
        if not text:
            return False
        emit_trace(
            "correction_applied",
            phase=initial_phase,
            title=f"Request corrected · attempt {attempt} → {attempt + 1}",
            detail={
                "attempt": attempt,
                "originalRequest": request_text,
                "correctedRequest": text,
                "verdict": validation.verdict,
                "reason": validation.reason,
                "errors": list(request.slot_errors),
                "promptText": blocked_prompt[:4000],
            },
        )
        request_text = text
        prepared = False
        attempt += 1
        return True

    while True:
        # Acceptance-report `AL`: the moment the OSS Agent calls the A2A-T SDK. The span is written after the Task-T
        # exists, so the SDK call's own start/end is carried on it (the inner LLM spans are
        # separate).
        sdk_started = time.perf_counter()
        sdk_started_at = now_iso()
        if prepared:
            # The caller already generated and validated this exact Task-T. Re-running the two SDK
            # calls would duplicate two model turns and could, on a non-deterministic model,
            # disagree with the verdict already recorded next to this run.
            prompt_text = str(prepared_task_t)
            prompt_content = SimpleNamespace(
                prompt_text=prompt_text,
                template_uri=task_template_uri,
                extension_uri=None,
            )
        else:
            try:
                with trace_stage(
                    "task_t_modify_extraction" if modify_only else "task_t_slot_extraction"
                ):
                    # Every run, Create and Modify alike, extracts its Task-T from the operator's
                    # text. There is no structured shortcut: the text is the only source of
                    # business values. The SDK call is synchronous and can take minutes on a slow
                    # endpoint; run it off the event loop so the page keeps receiving activity
                    # frames while it waits.
                    prompt_content = await asyncio.to_thread(
                        prompt_client.generate_task_prompt_from_text,
                        _request_with_context(request_text, conversation_context),
                        task_template_uri,
                    )
            except PromptGenerationError as error:
                validation = _generation_task_validation(error)
                if validation is None:
                    raise
                # No Task-T exists, so there is nothing to send and no protocol negotiation to
                # start. Reuse the pre-send validation surface: the operator repairs the request
                # and the same run retries.
                emit_validation(
                    validation,
                    "",
                    task_template_uri,
                    initial_phase,
                    attempt=attempt,
                    started_at=sdk_started_at,
                    ended_at=now_iso(),
                    duration_ms=elapsed_ms(sdk_started),
                )
                if await accept_correction(validation, ""):
                    continue
                return end_blocked(with_target=True)
            prompt_text = _require_prompt_text(prompt_content, "the initial Task-T prompt")
        # A concurrent intent read (see the runtime) is awaited here, after generation, so the two
        # model turns overlap instead of running one after the other. Every later use of the
        # fields sees a plain mapping.
        intent_fields = await _resolve_intent_fields(intent_fields)
        emit_trace(
            "task_prompt_rendered",
            phase=initial_phase,
            title=_attempt_title(
                "Modify Task-T prompt rendered" if modify_only else "Task-T prompt rendered",
                attempt,
            ),
            started_at=sdk_started_at,
            ended_at=now_iso(),
            duration_ms=elapsed_ms(sdk_started),
            detail={
                "promptText": prompt_text,
                **({"prepared": True} if prepared else {}),
                "templateUri": prompt_content.template_uri or task_template_uri,
                "length": len(prompt_text),
                # The request this prompt was generated from. The operator's original request and
                # a later correction each name their own text next to the Task-T they produced.
                "userRequest": request_text,
                "attempt": attempt,
                **({"samplePhase": SAMPLE_PHASE_MODIFY} if modify_only else {}),
            },
        )
        # The client no longer re-extracts the rendered Task-T with the SDK content validation.
        # The accept refill and the decision grounding read the values back from the prompt the
        # client just rendered, so a raw-intent run keeps the operator's values instead of
        # falling back to the intent fields alone.
        initial_filled = _merge_initial_filled(None, intent_fields)
        for key, value in read_task_t_fields(prompt_text).items():
            if value is not None and not (isinstance(value, str) and not value.strip()):
                initial_filled[key] = value
        if prepared and prepared_filled:
            # The caller's own extraction is authoritative when it supplied the Task-T.
            initial_filled = _merge_initial_filled(
                TaskValidation("passed", None, [], None, 0, dict(prepared_filled), 1),
                initial_filled,
            )
        # The only local interception left is the slot extraction, which blocks before a Task-T
        # exists. A generated Task-T is recorded as local passing evidence so the tester's
        # validate column and the timeline keep their shape; nothing is sent differently.
        emit_validation(
            TaskValidation("passed", None, [], None, 0, dict(initial_filled), 1, "local"),
            "",
            task_template_uri,
            initial_phase,
            attempt=attempt,
        )
        break
    # The decision after any proposal must keep the Task-T this run actually dispatched. A
    # Modify run may have corrected the operator's windows; rebuilding the target from the raw
    # request would reintroduce the overlap the send-time correction removed.
    _set_current_task_t(provider, prompt_text)
    if on_intent_ready is not None and not await on_intent_ready(prompt_text):
        # The engineer did not confirm the structured intent, so the Task-T never leaves the
        # client side. No message is sent and no task is created.
        blocked = ClientFlowResult()
        blocked.final_state = FINAL_STATE_INTENT_NOT_CONFIRMED
        _fill_result(blocked, None)
        return blocked

    initial_metadata: dict[str, object] = {
        prompt_content.extension_uri or TASK_T_EXTENSION_URI: prompt_text,
        TEMPLATE_URI_METADATA_KEY: prompt_content.template_uri or task_template_uri,
    }
    # ``samplePhase`` is sample-only bookkeeping and is not part of the A2A-T interface, so it
    # never travels on the wire. The server still derives Modify from the Task-T operation type
    # and keeps reading the marker for older external clients.
    initial_request = _build_message_request(
        metadata=initial_metadata,
        label=resolved_label,
        context_id=target_context_id if modify_only else None,
        task_id=target_task_id if modify_only else None,
    )
    # Declare Negotiation-T alongside Task-T: the vendor EMS only returns a structured negotiation
    # (Negotiation-T metadata plus negotiationContext) when the negotiation extension is declared.
    # Declaring Task-T alone makes it answer with a bare Message whose empty metadata the client
    # cannot distinguish from a negotiation-ended message.
    initial_context = _call_context(
        (TASK_T_EXTENSION_URI, NEGOTIATION_T_EXTENSION_URI),
        call_timeout_seconds,
        traceparent=_sdk_traceparent(sdk_trace),
    )

    result = ClientFlowResult()
    context_id: str | None = None
    # The Task every negotiation reply continues. A Modify run starts from the selected Task; a
    # create run learns it from the server's own events. A reply without it makes the server open
    # (or look for) a new Task instead of continuing this one.
    task_id: str | None = target_task_id if modify_only else None
    exchanges = 0
    # One grounded decision turn per negotiation round; a second ungrounded accept is terminal.
    reasked_rounds: set[tuple[str, int]] = set()
    # Counts the inbound proposals of this run; a vendor frame without a negotiationContext gets
    # this number as its round.
    negotiation_rounds = 0
    # Only used when a vendor frame names no context either; the reply still needs an id.
    inferred_negotiation_id = str(uuid.uuid4())
    emit_message_sent(
        initial_request,
        phase=PHASE_TASK_MODIFY if modify_only else PHASE_TASK_VALIDATION,
        title="Modify Task-T sent" if modify_only else "Task-T sent",
        performative="TASK_T",
        round_number=None,
        context_id=target_context_id if modify_only else None,
    )
    _LOGGER.info("client flow started: transport=%s", type(transport).__name__)
    batch = await send_with_wait_activity(
        initial_request,
        initial_context,
        stage="task_t_modify_send" if modify_only else "task_t_send",
    )
    exchanges += 1
    collect(batch)
    context_id = context_id or _context_id_of(batch)
    task_id = task_id or _task_id_of(batch)

    def finish(state: str) -> ClientFlowResult:
        """Record the terminal state, fill the result and log the outcome."""
        result.final_state = state
        _fill_result(result, context_id)
        _LOGGER.info(
            "client flow finished: state=%s task_id=%s decisions=%d",
            result.final_state,
            result.task_id or "-",
            len(result.decisions),
        )
        return result

    while True:
        inbound = _find_negotiation_message(batch)
        if inbound is None:
            # Only the last phase can terminate the flow: an earlier round's proposal must not be
            # mistaken for the end message (webhook phases end at the report artifact). The prior
            # phases are passed so a report a blocking reply copied from them is not read as new.
            return finish(
                _final_state(batch, previous_events=result.events[: len(result.events) - len(batch)])
            )

        event, metadata = inbound
        context_id = context_id or _string_field(event, "context_id")
        task_id = _string_field(event, "task_id") or task_id
        negotiation_rounds += 1
        frame = _read_vendor_frame(metadata)
        session, context_rules = _vendor_negotiation_session(
            metadata,
            frame,
            round_number=negotiation_rounds,
            fallback_id=context_id or inferred_negotiation_id,
        )
        if session is None:
            raise ClientFlowError(_ERROR_NO_SESSION)
        context_id = context_id or session.id

        if session.performative is NegotiationPerformative.ABORT:
            _LOGGER.info("negotiation aborted by the server at round %s", session.round)
            return finish(FINAL_STATE_NEGOTIATION_ABORTED)
        if session.performative is not NegotiationPerformative.PROPOSE:
            raise ClientFlowError(_ERROR_NO_PROPOSE)

        template_uri, kind, inferred_kind = _resolve_propose_template(
            metadata, frame, infer_missing_template_uri=infer_missing_negotiation_kind
        )
        propose, body_rules = _propose_view(
            event, metadata, session, kind, template_uri, context_id, frame
        )
        normalizations = tuple(dict.fromkeys((*frame.rules, *context_rules, *body_rules)))
        if normalizations:
            _LOGGER.warning(
                "negotiation frame repaired before reading: %s", ", ".join(normalizations)
            )
        emit_trace(
            "decision_requested",
            phase=PHASE_NEGOTIATION,
            title=f"Decision requested · {kind.value} R{session.round}",
            round_number=session.round,
            context_id=context_id,
            detail={
                "negotiationKind": kind.value,
                "round": session.round,
                "maxRounds": session.max_rounds,
                "templateUri": template_uri,
                "content": propose.content,
                # Only the inferred case is flagged; a conformant propose keeps its frame unchanged.
                **({"templateUriInferred": True} if inferred_kind else {}),
                **({"metadataNormalizations": list(normalizations)} if normalizations else {}),
            },
        )
        _LOGGER.info(
            "proposal received: kind=%s round=%s/%s",
            kind.value,
            session.round,
            session.max_rounds,
        )
        if on_decision_requested is not None:
            on_decision_requested(propose, session)
        with log_context(
            negotiation_id=session.id or context_id,
            round=session.round,
            context_id=context_id,
        ):
            try:
                decision = await provider.respond(propose, session)
            except DecisionTimeoutError as exc:
                # The provider loop normally only notifies the page. Reaching here means the wait
                # sink was never installed; refuse to send an abort the operator never chose.
                raise ClientFlowError(_ERROR_DECISION_WAIT) from exc
            policy_outcome = None
            if _requires_auto_verification(provider) and apply_client_policy:
                decision, policy_outcome = apply_automated_decision(
                    decision,
                    kind=kind.value,
                    propose=propose,
                    baseline=initial_filled,
                    intent_fields=intent_fields,
                    policy=policy,
                )
                if policy_outcome.notes:
                    emit_trace(
                        "decision_policy_applied",
                        phase=PHASE_NEGOTIATION,
                        title="Client policy applied to the automatic decision",
                        round_number=session.round,
                        context_id=context_id,
                        detail={
                            "action": decision.action,
                            "notes": list(policy_outcome.notes),
                            "forcedAccept": policy_outcome.forced_accept,
                            "droppedFields": sorted(policy_outcome.dropped_fields),
                        },
                    )
            if (
                policy_outcome is not None
                and decision.action == "accept"
                and kind is NegotiationKind.INFORMATION
                and policy_outcome.dropped_fields
            ):
                # The server asked for a value and the model supplied one it could not source.
                # Dropping it silently would send an accept that does not answer the question.
                ungrounded = [
                    UngroundedValue(
                        field,
                        "",
                        "the model supplied an entity value neither the server nor the operator states",
                    )
                    for field in sorted(policy_outcome.dropped_fields)
                ]
                decision = None
            else:
                decision, ungrounded = await _ensure_grounded_decision(
                    provider,
                    decision,
                    propose,
                    session,
                    kind=kind,
                    baseline=initial_filled,
                    intent_fields=intent_fields,
                    carries_task_t=carries_task_t,
                    reasked=reasked_rounds,
                    trace_sink=trace_sink,
                )
        if decision is not None and decision.action == "counter":
            # A2A-T has no counter performative: a target/feasibility answer is an ACCEPT whose
            # result content names the corrected target, and an information answer is an ACCEPT
            # with values or a REJECT. Convert the sample-level action before anything is sent.
            text = (decision.counter_proposal or decision.rationale or "").strip()
            filled = dict(decision.filled_params or {})
            target = normalize_text(decision.counter_proposal) or normalize_text(decision.rationale)
            if target is not None and RATE_TARGET_FIELD not in filled:
                filled[RATE_TARGET_FIELD] = target
            update: dict[str, object] = {
                "action": "accept" if kind is not NegotiationKind.INFORMATION else "reject",
                "rationale": text or decision.rationale,
                "counter_proposal": None,
                "counter_params": None,
            }
            if filled:
                update["filled_params"] = filled
            if kind is NegotiationKind.TARGET:
                update["confirmed_intent"] = text or decision.rationale
            elif kind is NegotiationKind.FEASIBILITY:
                update["feasibility_summary"] = text or decision.rationale
            emit_trace(
                "counter_converted_to_accept",
                phase=PHASE_NEGOTIATION,
                title="Counter proposal converted to the A2A-T answer",
                round_number=session.round,
                context_id=context_id,
                detail={
                    "action": update["action"],
                    "kind": kind.value,
                    "target": target,
                },
            )
            decision = decision.model_copy(update=update)
        if decision is None:
            fields = ", ".join(f"{item.field}={item.value or '<missing>'}" for item in ungrounded)
            reason = f"The automatic decision for round {session.round} has no grounded value: {fields}."
            emit_trace(
                "decision_ungrounded",
                phase=PHASE_NEGOTIATION,
                title="Decision ungrounded",
                round_number=session.round,
                context_id=context_id,
                detail={
                    "fields": [item.field for item in ungrounded],
                    "values": {item.field: item.value for item in ungrounded},
                    "reason": reason,
                },
            )
            # An automatic decision that cannot be grounded is a refusal, not a request to end
            # the negotiation on the operator's behalf. In automatic mode there is no human
            # channel to surface it, so the client rejects and names the reason.
            reject_decision = NegotiationDecision(action="reject", rationale=reason)
            request, call_context = await _build_terminal_request(
                prompt_client=prompt_client,
                decision=reject_decision,
                kind=kind,
                session=session,
                context_id=context_id,
                label=resolved_label,
                propose_content=propose.content,
                performative=NegotiationPerformative.REJECT,
                call_timeout_seconds=call_timeout_seconds,
                task_id=task_id,
                sdk_trace=sdk_trace,
            )
            if on_decision_made is not None:
                on_decision_made(reject_decision, propose, session)
            result.decisions.append(reject_decision)
            emit_message_sent(
                request,
                phase=PHASE_RESOLUTION,
                title="Reject sent",
                performative=NegotiationPerformative.REJECT.value,
                round_number=session.round,
                context_id=context_id,
            )
            batch = await send_with_wait_activity(
                request, call_context, stage="negotiation_send"
            )
            exchanges += 1
            collect(batch)
            task_id = task_id or _task_id_of(batch)
            result.error = reason
            return finish(FINAL_STATE_DECISION_UNGROUNDED)
        _LOGGER.info("decision made: action=%s round=%s", decision.action, session.round)
        # Exactly one timeline row per decision: a consumer callback (Web UI/transcript) records
        # the decision itself, so the synthetic span would be an adjacent duplicate. Without a
        # callback (CLI), the flow emits the span so the decision still reaches the trace.
        if on_decision_made is not None:
            on_decision_made(decision, propose, session)
        else:
            emit_trace(
                "decision_made",
                phase=infer_decision_phase(decision.action),
                title=f"Decision made · {decision.action}",
                round_number=session.round,
                context_id=context_id,
                detail={
                    "action": decision.action,
                    "rationale": decision.rationale,
                    "filledParams": dict(decision.filled_params) if decision.filled_params else None,
                    "counterProposal": decision.counter_proposal,
                    "counterParams": dict(decision.counter_params) if decision.counter_params else None,
                    "confirmedIntent": decision.confirmed_intent,
                    "feasibilitySummary": decision.feasibility_summary,
                },
            )
        result.decisions.append(decision)

        if exchanges >= max_exchanges:
            raise ClientFlowError(f"The client flow exceeded {max_exchanges} exchanges.")

        if decision.action == "accept":
            dropped_values: list[str] = []
            request, call_context = await _build_accept_request(
                prompt_client=prompt_client,
                decision=decision,
                kind=kind,
                session=session,
                propose=propose,
                context_id=context_id,
                label=resolved_label,
                task_template_uri=task_template_uri,
                baseline=initial_filled,
                intent_fields=intent_fields,
                call_timeout_seconds=call_timeout_seconds,
                single_extension_per_message=single_extension_per_message,
                task_id=task_id,
                dropped=dropped_values,
                sdk_trace=sdk_trace,
            )
            if dropped_values:
                # The accept carried values the flow could not send; surface them instead of
                # letting the difference between the decision and the wire go unrecorded.
                emit_trace(
                    "decision_value_dropped",
                    phase=PHASE_RESOLUTION,
                    title="Accepted value dropped before sending",
                    round_number=session.round,
                    context_id=context_id,
                    detail={"fields": list(dropped_values), "action": decision.action},
                )
            send_phase = PHASE_RESOLUTION
            send_performative = NegotiationPerformative.ACCEPT.value
            send_title = "Accept sent"
        elif decision.action in ("reject", "abort"):
            # Only an explicit operator/agent decision may end the negotiation. Any other action
            # is a wiring error: sending ABORT as the fallback would terminate the remote Task on
            # behalf of a human who never chose it.
            performative = (
                NegotiationPerformative.REJECT
                if decision.action == "reject"
                else NegotiationPerformative.ABORT
            )
            request, call_context = await _build_terminal_request(
                prompt_client=prompt_client,
                decision=decision,
                kind=kind,
                session=session,
                context_id=context_id,
                label=resolved_label,
                propose_content=propose.content,
                performative=performative,
                call_timeout_seconds=call_timeout_seconds,
                task_id=task_id,
                sdk_trace=sdk_trace,
            )
            send_phase = PHASE_RESOLUTION
            send_performative = performative.value
            send_title = f"{performative.value.capitalize()} sent"
        else:
            raise ClientFlowError(f"Unsupported decision action: {decision.action}")

        emit_message_sent(
            request,
            phase=send_phase,
            title=send_title,
            performative=send_performative,
            round_number=session.round,
            context_id=context_id,
        )
        batch = await send_with_wait_activity(
            request, call_context, stage="negotiation_send"
        )
        exchanges += 1
        collect(batch)
        task_id = task_id or _task_id_of(batch)
        if decision.action in ("reject", "abort"):
            return finish(FINAL_STATE_NEGOTIATION_ENDED)
        if decision.action == "accept":
            # The vendor may open a new negotiation id on the same context id right after the
            # accept. That new PROPOSE is part of the accept response stream and must be decided;
            # only an accept batch without another proposal finishes the flow.
            if _find_negotiation_message(batch) is None:
                return finish(
                    _final_state(
                        batch,
                        previous_events=result.events[: len(result.events) - len(batch)],
                    )
                )


# ----------------------------------------------------------------------
# Request construction
# ----------------------------------------------------------------------


