"""Application assembly of the RAN energy-saving A2A-T server.

The module builds the AgentCard (declaring the Task-T and Negotiation-T extensions), the A2A
request handler, the Starlette app and its discovery card. One agent serves both request forms:
the pre-task negotiation handler runs in front of the local RAN executor when a request declares
or carries the Task-T extension, and a standard A2A Task lifecycle otherwise. All negotiation
happens before a Task is created and the server uses no ADK agent.

The SDK is pointed at a temporary ``.env`` carrying ``A2AT_LLM_PROVIDER=openai_traced``; the SDK
reads its configuration from a file, not from process environment variables, so the temporary copy
is the non-destructive way to honor the sample configuration.

Run Explorer: when ``A2AT_SAMPLE_TRACE_URL`` (Web UI) or ``A2AT_SAMPLE_TRACE_DIR`` (CLI file) is
set, the runtime attaches the matching trace emitter as the process-wide span sink, so the server
side of a cross-process run reaches the client timeline (design §4).
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast

import httpx
import uvicorn
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_rest_routes
from a2a.server.tasks import BasePushNotificationSender
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.server.tasks.task_store import TaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentProvider,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH, TransportProtocol
from a2a_t.core.metadata import NEGOTIATION_T_EXTENSION_URI, TASK_T_EXTENSION_URI
from a2a_t.server.a2at_server import A2ATServer
from shared.agent_card import (
    AGENT_CARD_DESCRIPTION,
    AGENT_CARD_EXAMPLE,
    AGENT_CARD_NAME,
    AGENT_CARD_ORGANIZATION,
    AGENT_CARD_PROVIDER_URL,
    AGENT_CARD_SKILL_ID,
)
from shared.config import SERVER_AUTH_TOKEN_ENV_KEY, SampleConfig, load_config
from shared.http_security import (
    BearerAuthMiddleware,
    install_health_routes,
    install_metrics_route,
    sqlite_ready,
    validate_bind_security,
)
from shared.logging_setup import configure_logging
from shared.run_constants import (
    MAX_ROUNDS,
    PROTOCOL_A2A_NAME,
    PROTOCOL_A2A_T,
    PROTOCOL_MODE_BOTH,
    PROTOCOL_PURE,
    SERVER_PROTOCOL_MODES,
    normalize_protocol_name,
)
from shared.sdk_env import prepare_sdk_env
from shared.sdk_observability import install_flush_at_exit, sdk_observability_config
from shared.trace import FileTraceEmitter, HttpTraceEmitter, set_global_sink
from shared.trace_propagation import TracePropagationMiddleware
from shared.traced_llm import register_traced_providers
from starlette.applications import Starlette
from starlette.middleware import Middleware

from testing.mock_ran_agent.negotiation_policy import NegotiationState, PolicyDecision
from testing.mock_ran_agent.pre_task_negotiation import PreTaskNegotiationHandler, TaskTPrecheck
from testing.mock_ran_agent.pure_a2a import (
    PureTaskHandler,
    TaskRequestDispatcher,
    is_standard_a2a_request,
)
from testing.mock_ran_agent.pure_target_policy import PureTargetPolicy
from testing.mock_ran_agent.push_config_store import SinglePushNotificationConfigStore
from testing.mock_ran_agent.server_agent_spec import ServerAgentFactory
from testing.mock_ran_agent.server_executor import (
    NegotiationAgentExecutor,
    PureResolver,
    TaskRequestHandler,
    build_negotiation_executor,
)
from testing.mock_ran_agent.sqlite_task_store import SqliteTaskStore

#: Temporary SDK ``.env`` directory prefix of the server runtime.
SERVER_ENV_PREFIX: Final[str] = "a2at-ran-energy-saving-env-"

_LOGGER = logging.getLogger("ran_energy_saving.server_app")

#: Routes that stay public when the server requires a bearer token.
SERVER_PUBLIC_PATHS: Final[frozenset[str]] = frozenset({"/", "/health", "/ready", AGENT_CARD_WELL_KNOWN_PATH})


@dataclass(frozen=True)
class ServerRuntime:
    """Assembled server runtime exposed to ``main`` and tests.

    Attributes:
        config: resolved sample configuration.
        agent_card: card served at ``/.well-known/agent-card.json`` and registered.
        prompt_server: A2A-T SDK server facade.
        pre_task_handler: pre-task negotiation handler.
        executor: outer executor used by the request handler.
        task_store: Task store backing the A2A Task lifecycle (SQLite when configured).
        app: Starlette application.
        trace_emitter: Run Explorer emitter attached to this process, when configured.
    """

    config: SampleConfig
    agent_card: AgentCard
    prompt_server: A2ATServer
    pre_task_handler: TaskRequestHandler
    executor: NegotiationAgentExecutor
    task_store: TaskStore
    app: Starlette
    trace_emitter: HttpTraceEmitter | FileTraceEmitter | None = None


def build_trace_emitter(config: SampleConfig | None = None) -> HttpTraceEmitter | FileTraceEmitter | None:
    """Build the server trace emitter from the resolved configuration.

    ``A2AT_SAMPLE_TRACE_URL`` selects the cross-process HTTP transport to the Web UI (with
    ``A2AT_SAMPLE_TRACE_TOKEN``); otherwise ``A2AT_SAMPLE_TRACE_DIR`` selects the CLI JSONL file
    ``<dir>/<runId>/server-trace.jsonl``. Without either key the server emits no trace. A caller
    without a resolved config keeps the process-environment fallback (tests, embedding).
    """
    base_url = (config.trace_url if config is not None else "") or os.environ.get(
        "A2AT_SAMPLE_TRACE_URL", ""
    ).strip()
    if base_url:
        token = (config.trace_token if config is not None else "") or os.environ.get(
            "A2AT_SAMPLE_TRACE_TOKEN", ""
        ).strip()
        return HttpTraceEmitter(base_url, token)
    directory = (config.trace_dir if config is not None else "") or os.environ.get(
        "A2AT_SAMPLE_TRACE_DIR", ""
    ).strip()
    if directory:
        return FileTraceEmitter(Path(directory))
    return None


def build_agent_card(*, host: str, port: int, secured: bool = False) -> AgentCard:
    """Build the AgentCard with the Task-T and Negotiation-T extension declarations.

    Args:
        host: bind host advertised to clients.
        port: bind port advertised to clients.
        secured: declare HTTP bearer authentication so a client discovers the requirement.
    """
    card = AgentCard(
        name=AGENT_CARD_NAME,
        description=AGENT_CARD_DESCRIPTION,
        version="1.0.0",
        provider=AgentProvider(organization=AGENT_CARD_ORGANIZATION, url=AGENT_CARD_PROVIDER_URL),
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=True,
            extensions=[
                AgentExtension(
                    uri=TASK_T_EXTENSION_URI,
                    description="Extension of structured prompt TASK-T requests.",
                    required=False,
                ),
                AgentExtension(
                    uri=NEGOTIATION_T_EXTENSION_URI,
                    description="Extension of structured prompt Negotiation-T requests.",
                    required=False,
                ),
            ],
        ),
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json", "text/plain"],
        skills=[
            AgentSkill(
                id=AGENT_CARD_SKILL_ID,
                name="RAN energy saving",
                description=(
                    "Creates an energy-saving task based on the energy-saving intent, and "
                    "periodically reports energy-saving intent reports."
                ),
                tags=["energy saving"],
                examples=[AGENT_CARD_EXAMPLE],
            )
        ],
        security_schemes=(
            {"bearer": SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(scheme="bearer"))}
            if secured
            else {}
        ),
        security_requirements=([SecurityRequirement(schemes={"bearer": StringList()})] if secured else []),
    )
    card.supported_interfaces.add(
        url=f"http://{host}:{port}",
        protocol_binding=TransportProtocol.HTTP_JSON.value,
        protocol_version="1.0.0",
    )
    return card


def prepare_sdk_env_path(config: SampleConfig, env_path: Path | None = None) -> Path:
    """Return the ``.env`` file the A2A-T SDK should read.

    The caller-provided file (defaults to ``$CWD/.env``) is never modified: both modes write a
    temporary copy. In live mode the copy keeps the SDK endpoint values of the source file and
    normalizes empty or missing ``A2AT_LLM_*`` keys from :class:`SampleConfig`, so an empty
    ``A2AT_LLM_API_KEY`` becomes the local-proxy placeholder instead of failing the SDK's eager
    configuration validation.

    Args:
        config: resolved sample configuration.
        env_path: optional source ``.env`` path.

    Raises:
        FileNotFoundError: when the resolved file does not exist.
    """
    base_path = env_path or Path.cwd() / ".env"
    if not base_path.exists():
        raise FileNotFoundError(f"Live mode requires an SDK .env file at {base_path}")
    return prepare_sdk_env(config, base_path, prefix=SERVER_ENV_PREFIX).path


def build_rest_app(
    *,
    agent_card: AgentCard,
    executor: NegotiationAgentExecutor,
    task_store: TaskStore | None = None,
    task_db_path: str | None = None,
    trace_emitter: HttpTraceEmitter | FileTraceEmitter | None = None,
    auth_token: str = "",
    observability_config: Any | None = None,
) -> Starlette:
    """Build the Starlette app with the AgentCard routes and the A2A REST routes.

    The push-notification machinery is assembled unconditionally: it idles in SSE mode and is used
    when a client registers a webhook. The sender's HTTP client is closed by the app lifespan; the
    optional Run Explorer emitter is flushed and stopped there too.

    Args:
        agent_card: card served at the well-known A2A route.
        executor: negotiation-aware AgentExecutor.
        task_store: A2A Task store; defaults to an in-memory store (tests/direct runs).
        task_db_path: SQLite file backing the task store, used by the readiness check.
        trace_emitter: optional Run Explorer span emitter.
        auth_token: bearer token every A2A route requires; the AgentCard and health routes stay
            public so discovery and probes work.
    """
    resolved_task_store: TaskStore = task_store if task_store is not None else InMemoryTaskStore()
    push_config_store = SinglePushNotificationConfigStore()
    push_httpx_client = httpx.AsyncClient(trust_env=False)
    push_sender = BasePushNotificationSender(push_httpx_client, push_config_store)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None, None]:
        del app
        yield
        await push_httpx_client.aclose()
        if trace_emitter is not None:
            trace_emitter.close()

    request_handler: Any = DefaultRequestHandler(
        agent_executor=executor,
        task_store=resolved_task_store,
        agent_card=agent_card,
        push_config_store=push_config_store,
        push_sender=push_sender,
    )
    if observability_config is not None:
        # ``both`` mode only: the SDK decorator emits the server-side protocol spans. The sample
        # TracePropagationMiddleware below stays, so the bridge span still carries the run id.
        from a2a_t.observability import A2ATRequestHandlerDecorator

        request_handler = A2ATRequestHandlerDecorator(
            request_handler,
            config=observability_config,
        )

    routes = [
        *create_agent_card_routes(agent_card),
        *create_rest_routes(cast(Any, request_handler)),
    ]
    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[
            *(
                [
                    Middleware(
                        BearerAuthMiddleware,
                        token=auth_token,
                        # Default-deny: the SDK also mounts a ``/{tenant}/...`` alias, so a prefix
                        # allowlist would leave that copy of every route unprotected.
                        protected_prefixes=("/",),
                        public_paths=SERVER_PUBLIC_PATHS,
                    )
                ]
                if auth_token
                else []
            ),
            # Attach the client's traceparent to an OTel context: the a2a-sdk request-handler
            # spans then join the client's Langfuse trace instead of starting a separate one.
            Middleware(TracePropagationMiddleware),
        ],
    )
    install_health_routes(
        app,
        service="ran-energy-saving-server",
        checks={"task_store": lambda: sqlite_ready(task_db_path)},
    )
    install_metrics_route(app)
    app.state.request_handler = request_handler
    app.state.task_store = resolved_task_store
    return app


def build_server_runtime(
    *,
    agent_factory: ServerAgentFactory,
    policy: Callable[[NegotiationState], PolicyDecision] | None = None,
    precheck: TaskTPrecheck | None = None,
    config: SampleConfig | None = None,
    env_path: Path | None = None,
    logger: logging.Logger | None = None,
    protocol_mode: str = PROTOCOL_A2A_T,
    pure_policy: PureTargetPolicy | None = None,
    complete_on_report: bool = False,
) -> ServerRuntime:
    """Assemble the full server runtime.

    Args:
        agent_factory: builder of the EMS planner graph for one accepted task.
        policy: negotiation decision function bound to the deployment's plan evaluator;
            defaults to the unbound state machine.
        precheck: deployment check of a semantically valid Task-T; defaults to trusting the SDK
            verdict.
        config: resolved sample configuration; defaults to :func:`shared.config.load_config`.
        env_path: optional ``.env`` source path.
        logger: optional logger shared by the gate and the runtime.
        protocol_mode: ``a2a-t`` keeps the existing pre-task gate with the plain fallback;
            ``pure`` installs only the extension-free INPUT_REQUIRED handler; ``both`` serves
            both forms in one agent, deciding per request from the Task-T extension.
        pure_policy: business policy of the pure target negotiation; when omitted, a policy with
            no configured baseline target is used (tests may inject one).
        complete_on_report: publish ``COMPLETED`` after the report instead of keeping the Task
            ``WORKING``. Defaults to the live EMS behaviour; tests may opt into completion.

    Returns:
        The assembled runtime, including the Starlette app.

    Raises:
        ValueError: when ``protocol_mode`` is unknown.
    """
    protocol_mode = normalize_protocol_name(protocol_mode)
    if protocol_mode not in SERVER_PROTOCOL_MODES:
        raise ValueError(
            f"Unsupported server protocol mode: {protocol_mode}; expected "
            f"{PROTOCOL_A2A_T}, {PROTOCOL_A2A_NAME} or {PROTOCOL_MODE_BOTH}"
        )
    resolved_logger = logger or _LOGGER
    resolved_config = config or load_config(env_path=env_path)
    validate_bind_security(
        resolved_config.host,
        resolved_config.server_auth_token,
        token_env_key=SERVER_AUTH_TOKEN_ENV_KEY,
    )
    register_traced_providers()
    trace_emitter = build_trace_emitter(resolved_config)
    if trace_emitter is not None:
        set_global_sink(trace_emitter)
    sdk_env_path = prepare_sdk_env_path(resolved_config, env_path)
    prompt_server = A2ATServer(env_path=sdk_env_path, logger=resolved_logger)
    from testing.mock_ran_agent.pure_target_policy import RegexPureTargetPolicy

    pure_handler = PureTaskHandler(
        policy=pure_policy or RegexPureTargetPolicy(),
        language=resolved_config.language,
        max_rounds=MAX_ROUNDS,
        # The standard-A2A entry serves the same region as the A2A-T gate; an unserved name opens
        # an information question instead of executing a plan the deployment cannot fulfil.
        served_region=resolved_config.ems_region,
        logger=resolved_logger,
    )
    negotiation_handler = PreTaskNegotiationHandler(
        prompt_server,
        max_rounds=MAX_ROUNDS,
        logger=resolved_logger,
        policy=policy,
        precheck=precheck,
    )
    pre_task_handler: TaskRequestHandler
    if protocol_mode == PROTOCOL_PURE:
        pre_task_handler = pure_handler
    elif protocol_mode == PROTOCOL_MODE_BOTH:
        # A2A-T is an optional extension of A2A. One agent serves both forms: a request that
        # declares or carries Task-T goes through the pre-task gate; everything else gets the
        # standard A2A Task lifecycle, exactly like a vendor EMS that exposes both surfaces.
        pre_task_handler = TaskRequestDispatcher(negotiation_handler, pure_handler)
    else:
        # A2A-T-only deployment: a request without the extension is handled (and rejected) by
        # the A2A-T gate, which is the protocol error a Task-T client expects.
        pre_task_handler = negotiation_handler
    pure_for_executor: bool | PureResolver = (
        is_standard_a2a_request if protocol_mode == PROTOCOL_MODE_BOTH else protocol_mode == PROTOCOL_PURE
    )
    executor = build_negotiation_executor(
        handler=pre_task_handler,
        agent_factory=agent_factory,
        config=resolved_config,
        pure=pure_for_executor,
        complete_on_report=complete_on_report,
    )
    task_store: TaskStore = (
        SqliteTaskStore(resolved_config.task_db_path) if resolved_config.task_db_path else InMemoryTaskStore()
    )
    secured = bool(resolved_config.server_auth_token)
    agent_card = build_agent_card(
        host=resolved_config.host,
        port=resolved_config.port,
        secured=secured,
    )
    app = build_rest_app(
        agent_card=agent_card,
        executor=executor,
        task_store=task_store,
        task_db_path=resolved_config.task_db_path,
        trace_emitter=trace_emitter,
        auth_token=resolved_config.server_auth_token,
        observability_config=sdk_observability_config(resolved_config),
    )
    app.state.config = resolved_config
    app.state.prompt_server = prompt_server
    app.state.pre_task_handler = pre_task_handler
    app.state.trace_emitter = trace_emitter
    return ServerRuntime(
        config=resolved_config,
        agent_card=agent_card,
        prompt_server=prompt_server,
        pre_task_handler=pre_task_handler,
        executor=executor,
        task_store=task_store,
        app=app,
        trace_emitter=trace_emitter,
    )


def main() -> None:
    """Entry point: assemble the runtime and start uvicorn."""
    configure_logging()
    env_path = Path.cwd() / ".env"
    resolved_env_path = env_path if env_path.exists() else None
    from testing.mock_ran_agent.agent.factory import build_server_agent
    from testing.mock_ran_agent.composition import (
        build_demo_negotiation_policy,
        build_demo_task_t_precheck,
    )
    from testing.mock_ran_agent.pure_policy import (
        build_demo_pure_agent,
        build_demo_pure_policy,
    )

    resolved_config = load_config(env_path=resolved_env_path)
    install_flush_at_exit(resolved_config)
    # Read the mode through the same resolver as every other setting: a manual start with the key
    # only in the per-run ``.env`` must serve the configured protocol, not silently fall back to
    # A2A-T.
    protocol_mode = resolved_config.protocol_mode
    pure_policy: PureTargetPolicy | None = None
    if protocol_mode in (PROTOCOL_PURE, PROTOCOL_MODE_BOTH):
        try:
            pure_policy = build_demo_pure_agent(resolved_config)
        except Exception:  # noqa: BLE001 - the demo must still start without a model endpoint
            _LOGGER.warning(
                "pure A2A agent model is unavailable; falling back to the regex policy",
                exc_info=True,
            )
            pure_policy = build_demo_pure_policy(resolved_config.language)
    runtime = build_server_runtime(
        agent_factory=build_server_agent,
        policy=build_demo_negotiation_policy(),
        precheck=build_demo_task_t_precheck(resolved_config.ems_region),
        config=resolved_config,
        env_path=resolved_env_path,
        protocol_mode=protocol_mode,
        pure_policy=pure_policy,
    )
    _LOGGER.info(
        "starting RAN energy-saving server on %s:%s (model_mode=%s, model=%s, language=%s, task_db=%s)",
        runtime.config.host,
        runtime.config.port,
        runtime.config.model_mode,
        runtime.config.model_label,
        runtime.config.language,
        runtime.config.task_db_path or "in-memory",
    )
    uvicorn.run(runtime.app, host=runtime.config.host, port=runtime.config.port)


if __name__ == "__main__":
    main()
