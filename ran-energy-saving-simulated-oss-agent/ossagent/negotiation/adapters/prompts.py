"""Prompt construction of the negotiation decision providers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from a2a_t.core.metadata import NegotiationContext
from data_model.models import DecisionBasis, NegotiationProposeView
from data_model.run_constants import PROTOCOL_A2A_T, PROTOCOL_PURE

from ossagent.negotiation.domain.manual_answer import missing_item_labels
from ossagent.negotiation.domain.policy import MUTABLE_FIELDS, ClientPolicy

#: Corrective user turn sent once when a live model answers with prose instead of a decision.
DECISION_RETRY_PROMPT = (
    "Your previous message did not contain a valid NegotiationDecision JSON object. "
    "Return exactly one JSON object with the decision fields and nothing else: no reasoning, "
    "markdown fences, or prose outside the JSON."
)

#: String fields of a decision. A model sometimes copies ``filled_params`` into one of them; the
#: parser unwraps a single-value object instead of discarding an otherwise valid decision.
_STRING_DECISION_FIELDS: Final[tuple[str, ...]] = (
    "confirmed_intent",
    "feasibility_summary",
)


def _decision_retry_prompt(problem: str = "") -> str:
    """Build the corrective turn, naming the invalid field when the parser knows it.

    A generic "no valid JSON" retry is useless for a model that did return JSON but put an object
    in a string field: the model believes it is correct and repeats the same message. Naming the
    field and its expected type is what makes the retry actionable.
    """
    detail = f" The invalid part was: {problem}." if problem else ""
    return (
        f"{DECISION_RETRY_PROMPT}{detail} confirmed_intent, feasibility_summary and "
        "counter_proposal are JSON strings; filled_params and counter_params are JSON objects "
        "mapping exact Task-T parameter names to strings."
    )


#: Corrective user turn sent once when a decision contradicts itself (for example ``reject`` with
#: a filled plan). The model must choose one action; the provider never guesses which field it meant.
_A2A_T_CONSISTENCY_PROMPT: Final[str] = (
    "Your previous decision is self-contradictory: it returned action reject or abort together "
    "with fields that state an agreed plan (filled_params, counter_proposal, counter_params, "
    "confirmed_intent or feasibility_summary). Return one consistent NegotiationDecision JSON "
    "object and nothing else. On this A2A-T reply channel there is no counter action: to accept "
    "or correct a parameter, use action=accept and keep filled_params (plus confirmed_intent or "
    "feasibility_summary when the negotiation asks for one); to refuse, use action=reject with "
    "only rationale and omit every plan field. Supplying or correcting a parameter is never a "
    "rejection."
)

#: Standard A2A has a free-text channel: a corrected value is a counter, missing information an
#: accept.
_A2A_CONSISTENCY_PROMPT: Final[str] = (
    "Your previous decision is self-contradictory: it returned action reject or abort together "
    "with fields that state an agreed plan (filled_params, counter_proposal, counter_params, "
    "confirmed_intent or feasibility_summary). Return one consistent NegotiationDecision JSON "
    "object and nothing else. On this standard A2A reply channel, correct a value with "
    "action=counter plus counter_proposal and counter_params, or supply missing information with "
    "action=accept plus filled_params; to refuse, use action=reject with only rationale and omit "
    "every plan field. A parameter correction is never a rejection."
)


def decision_consistency_prompt(protocol: str = PROTOCOL_A2A_T) -> str:
    """Build the consistency retry turn for the reply channel this run actually uses."""
    if protocol == PROTOCOL_PURE:
        return _A2A_CONSISTENCY_PROMPT
    return _A2A_T_CONSISTENCY_PROMPT


#: Default A2A-T consistency prompt kept for callers that do not know the protocol.
DECISION_CONSISTENCY_PROMPT: Final[str] = decision_consistency_prompt(PROTOCOL_A2A_T)


def planned_step_retry_prompt(step_text: str, *, reason: str = "") -> str:
    """Build the corrective turn sent when a decision still has a concession step available.

    The step is derived deterministically by the caller from the operator request and the previous
    answer, so the model is not asked to invent a value. ``reason`` describes a non-reject trigger
    (a repeated answer or a placeholder); an empty reason keeps the historical reject wording.
    The turn keeps the output contract of the agent: one JSON decision, action counter, naming the
    step.
    """
    if reason:
        lead = f"Your previous decision {reason} and a concession step is still available: "
    else:
        lead = "Your previous decision was a rejection, but a concession step is still available: "
    return (
        f"{lead}{step_text} Return one NegotiationDecision JSON object with action=counter and "
        "counter_proposal naming exactly this step; do not reject while a step remains and do "
        "not concede further than this step."
    )


def target_correction_retry_prompt(corrected_target: str = "") -> str:
    """Build the corrective turn sent when the model rejected a correctable target question.

    ``corrected_target`` is the deterministic non-overlapping target derived from the request;
    when it is empty the model must still look for a grounded correction before rejecting.
    """
    if corrected_target:
        target = (
            "the request states overlapping windows and rates from which a non-overlapping "
            f"target can be corrected: {corrected_target} "
        )
    else:
        target = (
            "if the request states overlapping windows with rates, derive a non-overlapping "
            "corrected target from those stated values. "
        )
    return (
        "Your previous decision rejected a target-correction question, but "
        f"{target}Return one NegotiationDecision JSON object with action=counter and "
        "counter_proposal naming the corrected target; do not reject an overlap that can be "
        "corrected from the request."
    )


#: Corrective turn for a decision whose content was a placeholder or empty after cleanup.
PLACEHOLDER_DECISION_RETRY_PROMPT: Final[str] = (
    "Your previous decision contained no concrete answer: a placeholder or empty field was "
    "removed. Answer the actual proposal with a concrete NegotiationDecision JSON object and "
    "nothing else. Fill every applicable field with concrete content from this proposal; never "
    "write `...`, `…`, `N/A`, `null`, an empty string, or any other placeholder."
)

#: Reply grammar of one A2A-T hop: the protocol has no counter performative.
_A2A_T_REPLY_BLOCK: Final[str] = (
    "Reply channel: A2A-T.\n"
    "- Actions: accept, reject, abort. There is no counter action.\n"
    "- A concession is an accept: put the changed Task-T values in filled_params and the agreed\n"
    "  text in confirmed_intent (target) or feasibility_summary (feasibility).\n"
    "- reject ends the negotiation; abort terminates it. Use them only when no planned step\n"
    "  remains.\n"
)

#: Reply grammar of one standard-A2A hop: the answer is free text, not a performative.
_A2A_REPLY_BLOCK: Final[str] = (
    "Reply channel: standard A2A (the answer is one plain text message inside the Task).\n"
    "Standard A2A carries no negotiation type; read the proposal and apply the rule set it "
    "describes.\n"
    "- A concession or corrected plan is action=counter with counter_proposal set to the sentence\n"
    "  to send, for example `Lower the guaranteed throughput target to 5Mbps during the outage.`\n"
    "  The example shows the shape only: use your own value, and when the request names more than\n"
    "  one site or segment, name the site or segment whose value changes. For a time-segmented\n"
    "  target prefer the explicit target form, for example\n"
    "  `Set the guaranteed throughput targets: HH:MM-HH:MM→NMbps,HH:MM-HH:MM→NMbps.`,\n"
    "  listing every segment of the revised target (an unchanged segment keeps its rate).\n"
    "- On an information question, put every supplied value in filled_params (or counter_params)\n"
    "  under the exact Task-T parameter name. A counter_proposal with no structured value cannot\n"
    "  be sent, and the client decision basis (client conditions) is a valid source for the value.\n"
    "- action=accept is a plain agreement and is complete only when the question or the earlier\n"
    "  rounds state the plan. Supplied information goes in filled_params and is rendered as\n"
    "  sentences. Never answer an information or target question with a bare accept that carries\n"
    "  no value.\n"
    "- action=reject is a refusal sentence; the server is not required to act on it. Use it only\n"
    "  when no grounded value exists.\n"
)


def _protocol_block(protocol: str) -> str:
    """Render the reply grammar of the protocol this decision is sent on."""
    return _A2A_REPLY_BLOCK if protocol == PROTOCOL_PURE else _A2A_T_REPLY_BLOCK


def _type_line(propose: NegotiationProposeView, protocol: str) -> str:
    """Return the proposal-type line; standard A2A has no negotiation-type extension."""
    if protocol == PROTOCOL_PURE:
        return (
            "Negotiation type: none (standard A2A has no negotiation-type extension)\n"
            "Read the proposal and apply the rule set it describes: an information request, a "
            "target correction, or a feasibility objection.\n"
        )
    return f"Negotiation type: {propose.kind}\n"


def _proposal_title(protocol: str) -> str:
    """Render the opening line that names the protocol of the question."""
    if protocol == PROTOCOL_PURE:
        return "Answer the following standard-A2A negotiation question.\n"
    return "Answer the following A2A-T negotiation proposal.\n"


def _original_request_block(user_request: str | None) -> str:
    """Render the original operator request, or nothing."""
    return f"Original user request:\n{user_request}\n\n" if user_request else ""


def _current_task_t_block(current_task_t: str | None) -> str:
    """Render the Task-T this run actually dispatched, or nothing."""
    if not (current_task_t and current_task_t.strip()):
        return ""
    return (
        "Current dispatched Task-T (the Task-T this run actually sent; for a Modify it is the "
        "corrected form of the request):\n"
        f"{current_task_t.strip()}\n\n"
        "Keep the current Task-T's time-window boundaries and entity values when answering "
        "this proposal unless the proposal explicitly changes them. Do not rebuild the target "
        "from the original user request when the current Task-T corrected it.\n\n"
    )


def _conversation_context_block(conversation_context: str | None) -> str:
    """Render the earlier turns of this client conversation, or nothing."""
    if not (conversation_context and conversation_context.strip()):
        return ""
    return f"Conversation context (earlier turns):\n{conversation_context.strip()}\n\n"


def build_decision_instruction(
    base: str,
    *,
    protocol: str = PROTOCOL_A2A_T,
    user_request: str | None = None,
    current_task_t: str | None = None,
    decision_basis: DecisionBasis | None = None,
    policy: ClientPolicy | None = None,
) -> str:
    """Build the agent instruction: the fixed output contract plus the per-run facts.

    These blocks are constant for a run. Putting them in the instruction keeps them out of the
    session event log, so a multi-round negotiation does not replay the shared principles once per
    earlier round. The per-turn proposal facts — including the earlier rounds of this negotiation —
    stay in the user prompt: the instruction is built once per model call from run-level state, and
    a block that changes every round must not live there.

    ``protocol`` selects the reply grammar: A2A-T answers with a performative, standard A2A with
    free text. The decision basis carries the business rule only; how the concession is expressed
    belongs to the channel this run actually sends on.
    """
    blocks = (
        base.strip(),
        _protocol_block(protocol).rstrip(),
        _original_request_block(user_request).rstrip(),
        _current_task_t_block(current_task_t).rstrip(),
        _decision_basis_block(decision_basis).rstrip(),
        _policy_block(policy).rstrip(),
    )
    return "\n\n".join(block for block in blocks if block)


def build_decision_prompt(
    propose: NegotiationProposeView,
    session: NegotiationContext,
    *,
    protocol: str = PROTOCOL_A2A_T,
    user_request: str | None = None,
    current_task_t: str | None = None,
    conversation_context: str | None = None,
    decision_basis: DecisionBasis | None = None,
    policy: ClientPolicy | None = None,
    include_static_blocks: bool = True,
) -> str:
    """Build the user message handed to the ADK decision agent for one proposal.

    The prompt carries facts only: the proposal and the server options, plus the per-run facts
    when ``include_static_blocks`` is true. Negotiation rules live in the decision basis
    (:mod:`ossagent.negotiation.domain.principles`) and the output contract lives in the instruction, so a
    rule is never restated per turn. Dynamic instruction mode moves the per-run facts to the
    instruction and passes ``include_static_blocks=False``; the legacy prompt mode keeps them here.

    The conversation context stays in this per-turn prompt in both modes: it lists the earlier
    rounds of the negotiation, which changes on every round. Keeping it in the instruction made a
    multi-round reply lose its own history, so the model repeated the same answer to the same
    objection (yellow-zone run 4673925a).

    The original user request matters for target/feasibility proposals: their rendered content
    states the conflict but not the concrete throughput target, so a model without the request
    cannot propose a corrected, non-overlapping target and tends to loop through the tools. The
    decision basis (shared principles plus optional case conditions) is the client's own
    acceptance ground.
    """
    static = (
        f"{_protocol_block(protocol)}"
        f"{_original_request_block(user_request)}"
        f"{_current_task_t_block(current_task_t)}"
        f"{_decision_basis_block(decision_basis)}"
        f"{_policy_block(policy)}"
        if include_static_blocks
        else ""
    )
    history = _conversation_context_block(conversation_context)
    options = ""
    if propose.options is not None and propose.options.options:
        values = "; ".join(option.value for option in propose.options.options if option.value)
        options = f"Server options for {propose.options.field}: {values}\n\n"
    pure_concession = _pure_concession(propose)
    pure_fact = (
        "This is a standard-A2A prose question. The server names no concrete alternative plan; "
        "that is normal for this question and is not a reason to reject. The client names "
        "its own next concession step, and rejects only when no step remains.\n"
        if pure_concession
        else ""
    )
    return (
        f"{_proposal_title(protocol)}"
        f"{_type_line(propose, protocol)}"
        f"Round: {session.round} of {session.max_rounds}\n"
        f"Proposal template: {propose.template_uri or 'unknown'}\n"
        f"{static}"
        f"{history}"
        "Proposal content:\n"
        f"{propose.content}\n\n"
        f"{options}"
        f"{pure_fact}"
    )


def _decision_basis_block(basis: DecisionBasis | None) -> str:
    """Render the optional client decision basis of one tester run, or nothing.

    A run without a basis must keep the historical prompt byte for byte, so the whole section is
    omitted rather than rendered empty.
    """
    if basis is None:
        return ""
    principles = basis.principles.strip() or "(none)"
    conditions = basis.client_conditions.strip()
    version = basis.principles_version.strip()
    heading = "Client decision basis (shared negotiation principles"
    heading += f", version {version})" if version else ")"
    if not conditions:
        # An empty block must not read as a constraint that overrides the principles: the
        # yellow-zone run cited "case-specific conditions" that were empty as a reason to reject.
        return (
            f"{heading}:\n"
            f"{principles}\n\n"
            "Case-specific client conditions:\n(none)\n\n"
            "No case-specific conditions apply; the shared negotiation principles alone govern "
            "this reply.\n\n"
        )
    return (
        f"{heading}:\n"
        f"{principles}\n\n"
        "Case-specific client conditions:\n"
        f"{conditions}\n\n"
        "Case-specific client conditions take precedence over the shared negotiation "
        "principles.\n\n"
    )


def _policy_block(policy: ClientPolicy | None) -> str:
    """Render the static client acceptance policy of one run.

    The policy never changes during a run. A tool that returns it makes a non-converging model
    call it again and again, so the values live in the prompt instead.
    """
    floor = policy.min_throughput_mbps if policy is not None else None
    floor_text = f"{floor:g} Mbps" if floor is not None else "none configured"
    return (
        "Client acceptance policy:\n"
        f"- Hard floor on guaranteed throughput: {floor_text}.\n"
        "- Task-T fields a negotiation may change: "
        f"{', '.join(MUTABLE_FIELDS)}.\n\n"
    )


def _pure_concession(propose: NegotiationProposeView) -> bool:
    """Return whether the proposal is a plan-less standard-A2A concession question."""
    parameters = propose.parameters
    return isinstance(parameters, Mapping) and parameters.get("pureConcession") is True


def build_manual_answer_prompt(
    propose: NegotiationProposeView,
    session: NegotiationContext,
    answer: str,
    *,
    protocol: str = PROTOCOL_A2A_T,
    user_request: str | None = None,
    conversation_context: str | None = None,
    include_static_blocks: bool = True,
) -> str:
    """Build the prompt that structures one engineer's manual answer into a decision.

    The engineer's words are the source of truth; the model only maps them onto the proposal's
    negotiation shape. For an information proposal it must put every supplied value into
    ``filled_params`` under the exact Task-T parameter name (the client flow merges them into the
    agreed Task-T on Accept). For target/feasibility it uses an Accept whose
    ``confirmed_intent`` / ``feasibility_summary`` carries the engineer's wording and whose
    ``filled_params`` carries any new target. On standard A2A the revised plan is a ``counter``;
    A2A-T has no counter performative.

    ``include_static_blocks`` mirrors :func:`build_decision_prompt`: dynamic instruction mode
    passes ``False`` because the instruction already carries the run-level facts (the request,
    the dispatched Task-T, the basis and the policy). The conversation context stays in this
    per-turn prompt in both modes: it changes on every round and the instruction is built once.
    """
    original = (
        f"{_protocol_block(protocol)}{_original_request_block(user_request)}"
        if include_static_blocks
        else ""
    )
    history = _conversation_context_block(conversation_context)
    required_items = missing_item_labels(propose.content)
    items_block = (
        "Parsed required items:\n" + "\n".join(f"- {item}" for item in required_items) + "\n\n"
        if required_items
        else ""
    )
    if propose.kind == "information":
        action_rule = (
            "The engineer is supplying missing information: use action=accept and put every value "
            "the engineer supplied into filled_params, keyed by the exact Task-T parameter name "
            "(for example guaranteedThroughputTarget). Write guaranteedThroughputTarget in the "
            "Task-T form {HH:MM-HH:MM,NMbps}; a full-period rate becomes {00:00-24:00,NMbps}. If "
            "the engineer explicitly refuses, use action=reject. Do not use action=counter for an "
            "information proposal."
        )
    elif protocol == PROTOCOL_PURE:
        action_rule = (
            "The engineer is answering a target/feasibility proposal on a standard-A2A free-text "
            "hop. Use action=counter with the engineer's wording in counter_proposal; a revised "
            "plan is a counter. Use action=accept only when the engineer agrees to a plan the "
            "question states. If the engineer refuses, use action=reject."
        )
    else:
        action_rule = (
            "The engineer is answering a target/feasibility proposal. Use action=accept with the "
            "engineer's wording in confirmed_intent for a target proposal or feasibility_summary for "
            "a feasibility proposal. Put any new guaranteedThroughputTarget in filled_params. There "
            "is no counter action in A2A-T: a revised plan is still an accept. If the engineer "
            "refuses, use action=reject."
        )
    return (
        f"Structure the engineer's manual answer to a "
        f"{'standard-A2A negotiation question' if protocol == PROTOCOL_PURE else 'A2A-T negotiation proposal'}.\n"
        f"{_type_line(propose, protocol)}"
        f"Round: {session.round} of {session.max_rounds}\n"
        f"Proposal template: {propose.template_uri or 'unknown'}\n"
        f"{original}"
        f"{history}"
        "Proposal content:\n"
        f"{propose.content}\n\n"
        f"{items_block}"
        "Engineer's manual answer:\n"
        f"{answer.strip()}\n\n"
        f"{action_rule}\n"
        "Use only values the engineer actually supplied; never invent a missing value. "
        "The Original user request is context only: never copy a value from it into "
        "filled_params unless the engineer's manual answer above also states that value."
    )


