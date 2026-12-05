"""Model-driven request-understanding agent of the pure A2A endpoint.

The pure A2A endpoint has no A2A-T extension and therefore no rendered Task-T to validate. It
still has to understand the operator's plain request and apply the same simulated-EMS business
checks as the A2A-T gate. This module supplies that missing capability with its **own** prompt and
extraction schema: it deliberately does not import the A2A-T SDK, so the two protocol paths remain
independent implementations and a comparison between them stays meaningful.

The chat model extracts facts; the deterministic knowledge layer
(:mod:`testing.mock_ran_agent.ems_knowledge`) owns the business rules and the final verdict. A model
failure falls back to the deterministic extraction, so the reference server keeps working when the
LLM endpoint is unavailable.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Mapping
from typing import Any, Final

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from protocol.target_grammar import find_windows, parse_rates
from shared.run_constants import LANGUAGE_EN
from shared.trace import PHASE_NEGOTIATION, Span, current_trace, emit_span
from shared.trace_propagation import current_run_id

from testing.mock_ran_agent.ems_knowledge import (
    DEFAULT_TARGET_PROPOSAL,
    FULL_DAY,
    OPERATION_MODIFY,
    KnowledgeFinding,
    KnowledgeTarget,
    RequestFacts,
    build_knowledge_catalog,
    check_request_facts,
    parse_request_facts,
    render_target,
)
from testing.mock_ran_agent.pure_target_policy import (
    PureFinding,
    PureNegotiationState,
    PureResolution,
    PureTargetPolicy,
)

#: Capture stage of the pure A2A request-understanding LLM call.
PURE_AGENT_STAGE: Final[str] = "pure_agent"

_LOGGER = logging.getLogger("ran_energy_saving.pure_agent")

_SYSTEM_PROMPT: Final[str] = (
    "You are the RAN EMS request-understanding agent of the standard A2A endpoint. You extract "
    "facts from the operator request; deterministic business code decides whether the request "
    "needs a negotiation. Use the shared EMS knowledge below and do not invent data.\n\n"
    "Return one JSON object only, with no markdown:\n"
    '{"operation": "Create" | "Modify", "region": "string or null", '
    '"targets": [{"window": "HH:MM-HH:MM", "rate": "operator wording or numeric rate", '
    '"rate_mbps": number or null}], "outage_hours": number or null}\n\n'
    "Rules:\n"
    "- Keep the operator's target wording in \"rate\" and set \"rate_mbps\" to its numeric Mbps "
    "value. Omit a target rather than invent a rate you cannot determine.\n"
    "- A single full-period target uses the request's energy-saving time range as its window.\n"
    "- \"region\" is the deployment area the request acts on, or null when it names none.\n"
    "- \"outage_hours\" is the power-outage duration, or null when no outage is named.\n\n"
    f"{build_knowledge_catalog()}"
)


class PureAgentPolicy(PureTargetPolicy):
    """Pure A2A policy backed by a chat model plus the shared deterministic knowledge."""

    def __init__(
        self,
        *,
        model: Any | None,
        served_region: str = "",
        language: str = LANGUAGE_EN,
        logger: logging.Logger | None = None,
    ) -> None:
        """Create one policy.

        Args:
            model: chat model exposing ``ainvoke``; ``None`` keeps the deterministic path only.
            served_region: region this deployment serves.
            language: process-level language of the questions.
            logger: optional logger.
        """
        self._model = model
        self._served_region = served_region.strip()
        self._language = language
        self._logger = logger or _LOGGER
        # ``inspect`` and ``operation_for`` see the same text in one request; one entry keeps the
        # agent from paying for the same model turn twice.
        self._last_key: tuple[str, str] | None = None
        self._last_facts: RequestFacts | None = None

    async def inspect(self, text: str, language: str) -> PureFinding | None:
        """Return the negotiation the request needs, or ``None`` when it can execute."""
        facts = await self._understand(text, language)
        finding = self._first_finding(facts, language)
        if finding is None:
            return None
        return PureFinding(
            kind=finding.kind,
            question=finding.question,
            proposal=finding.proposal,
            operation=facts.operation,
        )

    async def operation_for(self, text: str, language: str) -> str:
        """Return the operation the request asks for (``Create`` or ``Modify``)."""
        return (await self._understand(text, language)).operation

    async def resolve(
        self, state: PureNegotiationState, answer: str, language: str
    ) -> PureResolution:
        """Merge the operator's answer and return the next protocol step."""
        answer_facts = parse_request_facts(answer, configured_region=self._served_region)
        if answer_facts.targets:
            # The answer is the authoritative target of this round. Keeping the original target
            # would make a feasibility concession impossible: the rejected rate would still be
            # present in the merged text.
            facts = RequestFacts(
                operation=self._operation(state.original_text),
                region=answer_facts.region
                or parse_request_facts(
                    state.original_text, configured_region=self._served_region
                ).region,
                targets=answer_facts.targets,
                outage_hours=answer_facts.outage_hours
                or parse_request_facts(
                    state.original_text, configured_region=self._served_region
                ).outage_hours,
            )
        else:
            facts = await self._understand(
                f"{state.original_text}\nOperator answer: {answer}", language
            )
        finding = self._first_finding(facts, language)
        if finding is None:
            target = render_target(facts) or answer
            return PureResolution(kind="resolved", target=target)
        if state.round >= state.max_rounds:
            return PureResolution(
                kind="rejected",
                reason=(
                    f"Negotiation did not converge after {state.max_rounds} rounds: "
                    f"{finding.detail}"
                ),
            )
        return PureResolution(kind="retry", question=finding.question)

    def _operation(self, text: str) -> str:
        """Return the operation of the original request (the answer only supplies a target)."""
        return parse_request_facts(text, configured_region=self._served_region).operation

    def _first_finding(self, facts: RequestFacts, language: str) -> KnowledgeFinding | None:
        """Return the first business finding of one request."""
        findings = check_request_facts(
            facts,
            served_region=self._served_region,
            language=language,
            proposal=DEFAULT_TARGET_PROPOSAL,
        )
        return findings[0] if findings else None

    async def _understand(self, text: str, language: str) -> RequestFacts:
        """Extract facts with the model, falling back to the deterministic parser."""
        key = (text, language)
        if self._last_key == key and self._last_facts is not None:
            return self._last_facts
        deterministic = parse_request_facts(text, configured_region=self._served_region)
        if self._model is None:
            return self._remember(key, deterministic)
        started = time.perf_counter()
        try:
            response = await self._model.ainvoke(
                [
                    SystemMessage(
                        content=(
                            f"The deployment serves: {self._served_region or 'unknown'}.\n\n"
                            f"{_SYSTEM_PROMPT}"
                        )
                    ),
                    HumanMessage(content=f"Operator request:\n{text}"),
                ]
            )
            content = _content_text(response)
            payload = _parse_json(content)
            merged = _merge_facts(deterministic, payload, text)
        except Exception as exc:  # noqa: BLE001 - the deterministic path must keep the server alive
            self._logger.warning("pure A2A request understanding failed: %s", exc)
            self._emit_span(
                status="error",
                started=started,
                text=text,
                response=None,
                error=f"{type(exc).__name__}: {exc}",
            )
            return self._remember(key, deterministic)
        self._emit_span(
            status="ok",
            started=started,
            text=text,
            response=content,
            tokens=_usage(response),
        )
        return self._remember(key, merged)

    def _remember(self, key: tuple[str, str], facts: RequestFacts) -> RequestFacts:
        """Cache the facts of the current request text (one entry)."""
        self._last_key = key
        self._last_facts = facts
        return facts

    def _emit_span(
        self,
        *,
        status: str,
        started: float,
        text: str,
        response: str | None,
        tokens: Mapping[str, object] | None = None,
        error: str | None = None,
    ) -> None:
        """Publish one LLM span for the request-understanding call."""
        trace = current_trace()
        emit_span(
            Span(
                run_id=trace.run_id or current_run_id() or "",
                span_id=f"llm_pure_agent_{uuid.uuid4().hex}",
                # This module must not import the A2A-T request-trace helper (it pulls the SDK),
                # so the span is emitted at the top level of the run's pure-A2A subtree.
                parent_span_id=None,
                context_id=trace.context_id or None,
                phase=PHASE_NEGOTIATION,
                actor="llm",
                side="server",
                kind="llm",
                stage=PURE_AGENT_STAGE,
                title="Pure A2A request understanding",
                purpose=(
                    "Extract the request facts and apply the shared EMS knowledge before a Task "
                    "is created or modified."
                ),
                status=status,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 3),
                model=_model_id(self._model) if self._model is not None else None,
                tokens=dict(tokens) if tokens is not None else None,
                error=error,
                detail={
                    "provider": "pure_agent",
                    "request": {"text": text},
                    "response": response,
                },
            )
        )


def _content_text(response: BaseMessage) -> str:
    """Return the text content of one model response."""
    content = getattr(response, "content", "")
    if isinstance(content, list):
        return "".join(str(part) for part in content)
    return str(content)


def _parse_json(content: str) -> Mapping[str, object]:
    """Parse the first JSON object of one model response."""
    start = content.find("{")
    end = content.rfind("}")
    if start < 0 or end < start:
        raise ValueError("the model response carries no JSON object")
    payload = json.loads(content[start : end + 1])
    if not isinstance(payload, Mapping):
        raise ValueError("the model response is not a JSON object")
    return payload


def _usage(response: BaseMessage) -> Mapping[str, object] | None:
    """Return the usage map of one model response, when the provider reports one."""
    usage = getattr(response, "usage_metadata", None)
    return dict(usage) if isinstance(usage, Mapping) else None


def _model_id(model: object) -> str:
    """Return the display model id of one chat model."""
    for attribute in ("model_name", "model"):
        value = getattr(model, attribute, None)
        if isinstance(value, str) and value:
            return value
    return type(model).__name__


def _merge_facts(
    deterministic: RequestFacts,
    payload: Mapping[str, object],
    text: str,
) -> RequestFacts:
    """Merge the model's facts with the deterministic ones.

    Deterministic facts win: the model helps with wording the parsers miss, but it cannot override
    a target, region or outage the shared knowledge already recognized.
    """
    operation = deterministic.operation
    model_operation = payload.get("operation")
    if operation != OPERATION_MODIFY and isinstance(model_operation, str):
        if model_operation.strip().lower() == OPERATION_MODIFY.lower():
            operation = OPERATION_MODIFY
    region = deterministic.region
    if region is None and isinstance(payload.get("region"), str):
        region = str(payload["region"]).strip() or None
    targets = deterministic.targets or _payload_targets(payload, text)
    outage = deterministic.outage_hours
    if outage is None:
        value = payload.get("outage_hours")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            outage = float(value)
    return RequestFacts(
        operation=operation,
        region=region,
        targets=targets,
        outage_hours=outage,
    )


def _payload_targets(
    payload: Mapping[str, object], text: str
) -> tuple[KnowledgeTarget, ...]:
    """Convert the model's target list into knowledge targets."""
    raw = payload.get("targets")
    if not isinstance(raw, list):
        return ()
    default_window = find_windows(text)
    start, end = default_window[0] if default_window else FULL_DAY
    targets: list[KnowledgeTarget] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        rate_text = str(item.get("rate") or "").strip()
        if not rate_text:
            continue
        windows = find_windows(str(item.get("window") or ""))
        target_start, target_end = windows[0] if windows else (start, end)
        rate_mbps = item.get("rate_mbps")
        if not isinstance(rate_mbps, (int, float)) or isinstance(rate_mbps, bool):
            rates = parse_rates(rate_text)
            rate_mbps = rates[0] if rates else None
        if rate_mbps is None:
            # A phrase without a rate is not a guaranteed-throughput target; the agent has to
            # ask for the rate instead of accepting a target it cannot check.
            continue
        targets.append(
            KnowledgeTarget(
                start=target_start,
                end=target_end,
                text=rate_text,
                rate_mbps=float(rate_mbps),
            )
        )
    return tuple(targets)


def build_pure_agent_model(config: Any) -> Any:
    """Build the chat model of the pure A2A request-understanding agent.

    The agent reuses the planner endpoint settings; a deployment can point it at a different
    model later without changing the protocol path.
    """
    from langchain_openai import ChatOpenAI

    kwargs: dict[str, Any] = {
        "model": config.planner_model,
        "timeout": config.planner_timeout_seconds,
        "max_retries": 0,
        "temperature": 0,
    }
    if config.planner_api_base:
        kwargs["base_url"] = config.planner_api_base
    if config.planner_api_key:
        kwargs["api_key"] = config.planner_api_key
    return ChatOpenAI(**kwargs)


__all__ = ["PURE_AGENT_STAGE", "PureAgentPolicy", "build_pure_agent_model"]
