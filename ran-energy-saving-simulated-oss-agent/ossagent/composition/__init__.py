"""Composition root of the OSS Agent.

The Web UI, the tester and the launcher all build the client through this module. It is the only
place that binds the sample business catalog (scenarios) and the decision subsystem to the
runtime, so ``ossagent.run`` never imports business assets at module import time.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ossagent.negotiation.adapters import DecisionSessions

from infra.config import (
    DECISION_INSTRUCTION_MODE_DYNAMIC,
    INTENT_MODE_PROCESSED,
    SampleConfig,
)
from data_model.run_constants import MODE_CONFIRM, MODE_MANUAL, PROTOCOL_A2A_T, PROTOCOL_PURE

from ossagent.composition.wiring.client_runtime import build_client_runtime


async def build_ossagent_runtime(
    config: SampleConfig,
    scenario: str,
    mode: str,
    transport: str,
    discovery: str,
    *,
    protocol: str = PROTOCOL_A2A_T,
    run_id: str = "",
    env_path: Path | None = None,
    trace_sink: Callable[[dict[str, object]], None] | None = None,
    prepared_task_t: str | None = None,
    prepared_filled: Mapping[str, object] | None = None,
    pure_reply_source: str = "",
    decision_sessions: DecisionSessions | None = None,
) -> Any:
    """Build one OSS Agent runtime with the sample business catalog."""
    from ossagent.scenarios.catalog import DemoRunCatalog
    from ossagent.negotiation.adapters.model import build_decision_model
    from ossagent.negotiation.domain.policy import ClientPolicy
    from ossagent.intent.adapters.adk import build_demo_intent_processor

    resolved_config = replace(config, discovery=discovery)
    policy = ClientPolicy.from_config(config)

    def decision_model_factory(model: Any) -> Any:
        """Build the decision agent; the basis and policy are stated in the prompt."""
        return build_decision_model(model)

    if protocol == PROTOCOL_PURE:
        from ossagent.negotiation.adapters.pure_confirmation import PureConfirmationAnswer

        run_spec = DemoRunCatalog.from_config(config).spec(
            scenario, language=config.language
        )
        if mode in (MODE_CONFIRM, MODE_MANUAL):
            # The pure hop has no protocol negotiation: the server asks with a plain text message
            # and the operator confirms the answer in the same card the A2A-T form uses. Confirm
            # mode adds the local OSS Agent recommendation; manual mode stays human-only.
            recommender = None
            if mode == MODE_CONFIRM:
                from infra.model_factory import build_traced_adk_model

                from ossagent.negotiation.adapters import AdkDecisionProvider

                recommender = AdkDecisionProvider(
                    model=build_traced_adk_model(config),
                    user_request=run_spec.user_request,
                    session_db_path=config.client_db_path,
                    agent_factory=decision_model_factory,
                    policy=policy,
                    run_id=run_id,
                    sessions=decision_sessions,
                    static_blocks_in_instruction=(
                        config.decision_instruction_mode == DECISION_INSTRUCTION_MODE_DYNAMIC
                    ),
                    protocol=protocol,
                )
            pure_answer = PureConfirmationAnswer(
                mode=mode,
                timeout_seconds=config.manual_decision_timeout_seconds,
                recommender=recommender,
            )
        else:
            # Automatic mode has no separate forwarder to draft a recommendation, so the client
            # agent answers the vendor's question itself. A tester run keeps its own case conditions as
            # the acceptance ground; every other run lets the process policy apply.
            from infra.model_factory import build_traced_adk_model

            from ossagent.negotiation.adapters import AdkDecisionProvider
            from ossagent.negotiation.adapters.pure_auto import build_auto_pure_answer

            provider = AdkDecisionProvider(
                model=build_traced_adk_model(config),
                user_request=run_spec.user_request,
                session_db_path=config.client_db_path,
                agent_factory=decision_model_factory,
                policy=policy,
                run_id=run_id,
                sessions=decision_sessions,
                static_blocks_in_instruction=(
                    config.decision_instruction_mode == DECISION_INSTRUCTION_MODE_DYNAMIC
                ),
                protocol=protocol,
            )
            # A value the client cannot ground is asked of the EMS (which owns the inventory) and
            # refused after three unanswered questions; the pure answer object owns that budget.
            pure_answer = build_auto_pure_answer(
                provider,
                policy,
                request_text=run_spec.user_request,
                apply_client_policy=pure_reply_source != "agent",
            )
    else:
        pure_answer = None

    # The display-only intent layer is opt-in for A2A-T; in raw mode skip building its ADK model
    # entirely so the run pays neither the model turn nor the object construction.
    intent_processor_factory = (
        build_demo_intent_processor if config.intent_mode == INTENT_MODE_PROCESSED else None
    )

    return await build_client_runtime(
        resolved_config,
        scenario,
        mode,
        transport,
        protocol=protocol,
        # The scenario profile follows the deployment (the .env that selects the vendor EMS), not
        # the engineer client's own discovery.
        catalog=DemoRunCatalog.from_config(config),
        run_id=run_id,
        env_path=env_path,
        trace_sink=trace_sink,
        decision_model_factory=decision_model_factory,
        pure_answer=pure_answer,
        intent_processor_factory=intent_processor_factory,
        prepared_task_t=prepared_task_t,
        prepared_filled=prepared_filled,
        decision_sessions=decision_sessions,
    )
