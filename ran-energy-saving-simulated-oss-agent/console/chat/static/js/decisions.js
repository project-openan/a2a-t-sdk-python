/** The human moments of the demo: intent review, validation and the negotiation decision. */

import { actionLabel, format } from "../copy.js";

/** Build approval 1: the engineer confirms the structured intent before the Task-T is sent. */
export function intentCard(state, copy) {
  const review = state.intentReview;
  if (review === null || review.resolved || state.finished) return null;
  return {
    type: "intent",
    kicker: copy.intentReview.kicker,
    title: copy.intentReview.title,
    text: copy.intentReview.text,
    detail: copy.intentReview.detail,
    validation: state.validation,
    options: [
      { action: "approve", label: copy.intentReview.confirm, primary: true },
      { action: "edit", label: copy.intentReview.edit },
      { action: "cancel", label: copy.intentReview.cancel, danger: true },
    ],
  };
}

/** Build the pre-send validation failure card, or ``null`` when the run was not blocked. */
export function validationCard(state, copy) {
  if (state.finalState !== "input_invalid" || state.validationDismissed) return null;
  const validation = state.validation;
  if (!isObject(validation) || validation.blocking !== true) return null;
  return {
    type: "validation",
    kicker: copy.validation.kicker,
    title: copy.validation.title,
    text: copy.validation.text,
    detail: copy.validation.retryHint,
    validation,
    rawRequest: state.rawRequest || state.userRequest || state.intentText || "",
    options: [
      { action: "retry", label: copy.validation.retry, primary: true },
      { action: "dismiss", label: copy.validation.dismiss },
    ],
  };
}

/**
 * Build the one negotiation card: server prompt, the OSS Agent recommendation, and the manual
 * override. Confirm mode opens the card only after the recommendation attempt completes, so the
 * recommendation (or its unavailable notice) is already present here.
 *
 * The card is mode-aware: a confirm card renders the recommendation as its own panel and keeps the
 * answer editor folded away; a manual card (or a confirm card whose recommendation failed) opens
 * on the editor. The mode travels on the frame, so a replayed card keeps the same shape.
 */
export function decisionCard(state, copy) {
  const decision = activeDecision(state);
  if (decision === null) return null;
  const round = decision.round ?? decision.proposal?.round ?? 1;
  const maxRounds = decision.maxRounds ?? decision.proposal?.max_rounds ?? 1;
  const kind = decision.proposal?.kind || "";
  const protocol = state.protocol || "a2a-t";
  const content =
    typeof decision.proposal?.content === "string" ? decision.proposal.content.trim() : "";
  const pure = protocol === "pure";
  const prefilled = pure && (kind === "target" || kind === "feasibility");
  const recommendation = isObject(decision.recommendation) ? decision.recommendation : null;
  const recommendationUnavailable = decision.recommendationUnavailable === true;
  const recommendationError =
    typeof decision.recommendationError === "string" ? decision.recommendationError.trim() : "";
  const mode = decision.mode || state.mode || (recommendation ? "confirm" : "manual");
  return {
    type: "decision",
    negotiationId: decision.proposal?.negotiation_id || decision.proposal?.context_id || "",
    mode,
    round,
    maxRounds,
    kind,
    protocol,
    kicker: copy.decision.kicker,
    title: format(copy.decision.title, { round, maxRounds }),
    askLabel: copy.decision.serverAsk,
    text: content || copy.negotiation.generic,
    recommendationView: buildRecommendationView(recommendation, copy),
    recommendationUnavailable,
    recommendationError,
    hasRecommendation: Boolean(recommendation),
    recommendedAction: recommendation?.action || null,
    recommendation,
    confirmLabel: recommendation ? confirmLabel(copy, kind, recommendation.action) : "",
    // An information question asks for a value; a pure target/feasibility proposal is prefilled,
    // so clearing it is an explicit edit that must still be sent.
    inputRequired: kind === "information" || prefilled,
    prefill: prefilled ? prefillFromProposal(content) : "",
    // A recommendation already carrying a terminal action is confirmed by the primary button;
    // the escape row only shows the actions the recommendation does not already choose.
    options: [
      ...(recommendation?.action === "reject"
        ? []
        : [{ action: "reject", label: copy.decision.reject, danger: true }]),
      ...(recommendation?.action === "abort"
        ? []
        : [{ action: "abort", label: copy.decision.abort, danger: true }]),
    ],
  };
}

/** Return the pending decision; a resolved card is hidden. */
function activeDecision(state) {
  if (state.finished) return null;
  if (state.decision !== null && !state.decision.resolved) return state.decision;
  return null;
}

/** The recommendation as its own panel: action badge, full rationale, and the values to send. */
function buildRecommendationView(recommendation, copy) {
  if (!isObject(recommendation)) return null;
  const action = typeof recommendation.action === "string" ? recommendation.action : "";
  return {
    action,
    actionLabel: action ? actionLabel(copy, action) : "",
    rationale: textValue(recommendation.rationale),
    rows: recommendationFields(recommendation, copy),
    // A terminal recommendation has no values to list; say what the client will send instead of
    // pretending the proposal is accepted as-is.
    emptyLabel:
      action === "reject"
        ? copy.decision.reject
        : action === "abort"
          ? copy.decision.abort
          : action === "counter"
            ? copy.decision.counterProposal
            : copy.decision.acceptAsIs,
  };
}

/** Primary label of the recommendation's confirm action. */
function confirmLabel(copy, kind, action) {
  if (action === "reject") return copy.decision.confirmReject || copy.decision.confirm;
  if (action === "abort") return copy.decision.confirmAbort || copy.decision.confirm;
  if (action === "counter") return copy.decision.confirmCounter || copy.decision.confirm;
  if (kind === "information") return copy.decision.confirmInformation || copy.decision.confirm;
  return copy.decision.confirmAccept || copy.decision.confirm;
}

/** Render the recommendation's concrete values as small label/value rows. */
function recommendationFields(recommendation, copy) {
  if (!isObject(recommendation)) return [];
  const rows = [];
  const filled = isObject(recommendation.filled_params) ? recommendation.filled_params : null;
  if (filled) {
    for (const [key, value] of Object.entries(filled)) {
      const text = formatValue(value);
      if (text) rows.push({ label: key, value: text });
    }
  }
  const confirmed = textValue(recommendation.confirmed_intent);
  if (confirmed) rows.push({ label: copy.decision.confirmedIntent, value: confirmed });
  const feasibility = textValue(recommendation.feasibility_summary);
  if (feasibility) rows.push({ label: copy.decision.feasibilitySummary, value: feasibility });
  const counter = textValue(recommendation.counter_proposal);
  if (counter) rows.push({ label: copy.decision.counterProposal, value: counter });
  return rows;
}

/** Prefill a pure target/feasibility answer with the proposal's own segments, else its text. */
function prefillFromProposal(content) {
  const segments = String(content || "").match(/\{[^{}]*\d+\s*Mbps[^{}]*\}/gi) || [];
  return segments.length > 0 ? segments.join(", ") : String(content || "").trim();
}

/** Build the decision payload of one Confirm / Send / Reject / Abort click. */
export function decisionPayload(card, action, copy, text = "") {
  const answer = String(text || "").trim();
  if (action === "confirm" && card.recommendation) {
    const recommendation = card.recommendation;
    return clean({
      action: recommendation.action,
      rationale: recommendation.rationale || copy.decision.acceptRationale,
      filled_params: recommendation.filled_params,
      counter_proposal: recommendation.counter_proposal,
      counter_params: recommendation.counter_params,
      confirmed_intent: recommendation.confirmed_intent,
      feasibility_summary: recommendation.feasibility_summary,
      // The trace records the provenance: the values are the AI suggestion the operator accepted.
      answerSource: "ai_recommendation",
    });
  }
  if (action === "reject") {
    return pureTerminal(
      card,
      {
        action: "reject",
        rationale: copy.decision.rejectRationale,
        answerSource: "operator",
      },
      copy.decision.pureRejectText,
    );
  }
  if (action === "abort") {
    return pureTerminal(
      card,
      {
        action: "abort",
        rationale: copy.decision.abortRationale,
        answerSource: "operator",
      },
      copy.decision.pureAbortText,
    );
  }
  const payload = {
    action: "accept",
    rationale: answer || copy.decision.acceptRationale,
    // Editing the recommendation is not the same fact as typing an answer from scratch.
    answerSource: card.hasRecommendation ? "operator_edited" : "operator",
  };
  if (answer) payload.answerText = answer;
  if (answer && card.kind === "target") payload.confirmed_intent = answer;
  if (answer && card.kind === "feasibility") payload.feasibility_summary = answer;
  return payload;
}

/** A pure run sends one plain text; a fixed refusal is that text, an A2A-T run uses the action. */
function pureTerminal(card, payload, text) {
  if (card.protocol === "pure" && text) payload.answerText = text;
  return payload;
}

/** Render one recommendation value as text; arrays are joined. */
function formatValue(value) {
  if (Array.isArray(value)) {
    return value.map((item) => formatValue(item)).filter((item) => item !== "").join(", ");
  }
  return textValue(value);
}

/** Render one scalar value as text, empty for a missing or unsupported value. */
function textValue(value) {
  if (typeof value === "string") return value.trim();
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return "";
}

/** Drop empty optional fields from one payload. */
function clean(payload) {
  const result = {};
  for (const [key, value] of Object.entries(payload)) {
    if (value !== null && value !== undefined && value !== "") result[key] = value;
  }
  return result;
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
