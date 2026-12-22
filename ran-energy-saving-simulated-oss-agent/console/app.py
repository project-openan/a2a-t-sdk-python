"""Composition root of the Web UI console.

``create_app`` builds the shared configuration, scenario catalog, run manager and decision
sessions, then composes the three console entries:

* ``console.chat.routes`` serves ``/``, ``/static``, ``/api/meta``, ``/api/runs`` and the
  run trace APIs;
* ``console.tester`` serves ``/tester``;
* ``console.status.routes`` serves ``/status``.

Protocol and page code live in those packages; this module only wires them. The language is
process-level and read-only and is exposed through ``GET /api/meta``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Final

from console.tester.langfuse_columns import TraceExportConfig
from console.tester.langfuse_export.config import ConfigError as LangfuseConfigError
from console.tester.langfuse_export.config import load_config as load_langfuse_config
from console.tester.langsmith_export.config import LangSmithConfigError
from console.tester.langsmith_export.config import load_langsmith_config
from ossagent.run.spec import RunCatalog
from ossagent.scenarios.scenario import PURE_PROTOCOL_SCENARIOS
from ossagent.run import (
    UI_MODES,
    ClientRuntimeLike,
    RunManager,
    RuntimeFactory,
)
from ossagent.store.ports import ClientStore
from ossagent.composition.wiring.client_runtime import build_poll_runtime
from infra.config import (
    DISCOVERY_DIRECT,
    DISCOVERY_EMS,
    PURE_HOP_EMS,
    SUPPORTED_DISCOVERY_MODES,
    SUPPORTED_INTENT_MODES,
    SUPPORTED_TRANSPORTS,
    TRANSPORT_WEBHOOK,
    SampleConfig,
)
from infra.http_security import (
    UI_TOKEN_COOKIE,
    BearerAuthMiddleware,
    install_health_routes,
    install_metrics_route,
    sqlite_ready,
    validate_bind_security,
)
from data_model.run_constants import (
    BRAND_ORANGE,
    DEMO_PROTOCOLS,
    MODE_CONFIRM,
    PROTOCOL_A2A_T,
    PROTOCOL_PURE,
    SUPPORTED_BRANDS,
)
from infra.tracing.trace import set_global_sink
from infra.tracing.propagation import TracePropagationMiddleware
from starlette.applications import Starlette
from starlette.middleware import Middleware
from console.tester.corpus.catalog import CaseCatalog
from console.chat.routes import (
    CHAT_DIR,
    TRACE_INGEST_PATH_PATTERN,
    build_chat_routes,
    chat_assets_present,
    ensure_chat_assets,
)
from console.chat.start_run import (
    StartRunDefaults,
    modify_request,
    resolve_default,
    scenario_request,
)
from console.status.routes import build_status_routes
from console.tester import build_tester_routes

_LOGGER = logging.getLogger("ran_energy_saving.web")

#: Seconds an SSE stream stays open after ``finished`` so late cross-process server spans arrive.
#:
#: The server trace emitter batches spans with a 0.5 s flush interval, so its last batch is posted
#: just after the client finishes. Closing the stream on ``finished`` would hide every server LLM
#: and tool span of a fresh run, so the handler forwards those frames during a short grace window.
FINISHED_GRACE_SECONDS: Final[float] = 2.0


def create_app(
    config: SampleConfig,
    *,
    runs_dir: Path | None = None,
    runtime_factory: RuntimeFactory | None = None,
    catalog: RunCatalog | None = None,
    env_path: Path | None = None,
    client_store: ClientStore | None = None,
    memory_turns: int = 6,
    default_scenario: str | None = None,
    default_mode: str | None = None,
    default_transport: str | None = None,
    default_discovery: str | None = None,
    finished_grace_seconds: float = FINISHED_GRACE_SECONDS,
    metrics_grace_seconds: float = 0.0,
    bind_host: str = "127.0.0.1",
    default_brand: str = BRAND_ORANGE,
    server_url: str | None = None,
    allow_insecure_bind: bool = False,
    intent_review: bool | None = None,
    protocol: str = PROTOCOL_A2A_T,
    protocols: tuple[str, ...] | None = None,
    ems_enabled: bool | None = None,
    tester_prompt_client: Any | None = None,
) -> Starlette:
    """Build the Starlette application of the Web UI.

    Args:
        config: process-level sample configuration (language and model mode are read-only).
        runs_dir: transcript directory; defaults to the sample ``runs/`` directory.
        runtime_factory: optional runtime builder (tests inject a deterministic double).
        catalog: run catalog of the deployment; defaults to the demo scenarios.
        env_path: source ``.env`` handed to the real client runtime.
        client_store: optional client persistence store (conversations, runs, negotiations).
        memory_turns: number of recent turns injected into the next run's prompts.
        default_scenario: scenario preselected by the page and used when a start body omits it;
            defaults to the first supported scenario.
        default_mode: decision mode preselected/used by default; defaults to ``auto``.
        default_transport: transport preselected/used by default; defaults to the process-level
            ``A2AT_SAMPLE_TRANSPORT`` value.
        default_discovery: discovery preselected/used by default; defaults to the process-level
            ``A2AT_SAMPLE_DISCOVERY`` value.
        finished_grace_seconds: seconds an event stream stays open after ``finished`` to forward
            the server spans that a cross-process run posts just after completion; ``0`` closes
            immediately (tests that do not exercise the race).
        metrics_grace_seconds: seconds a finished run waits before its per-run metrics are
            persisted, so the last batched server spans are included; ``0`` persists immediately
            (tests and callers that query live metrics only).
        bind_host: address the caller will bind; a non-loopback bind needs an auth token.
        default_brand: presentation color theme (``orange`` or ``huawei``); the page can switch it
            at runtime and remembers the choice in local storage.
        server_url: base URL of the A2A server.
        allow_insecure_bind: explicit opt-in for a trusted-LAN bind without ``A2AT_SAMPLE_AUTH_TOKEN``;
            only the Web UI exposes this, never the A2A server.
        intent_review: whether confirm mode waits for approval 1; defaults to true.
        protocol: default interaction protocol of this UI process.
        protocols: interaction protocols the page may switch between; defaults to ``(protocol,)``.
            ``("a2a-t", "pure")`` exposes both request forms of the same agent.
        ems_enabled: whether the deployment talks to the vendor EMS; when ``None``, the process
            discovery mode decides. It selects each protocol's default hop (A2A-T and standard
            A2A both direct to the EMS on a vendor deployment, otherwise to the external peer).
        tester_prompt_client: optional SDK prompt client injected into the tester's SDK stages
            (tests use a fake; production builds the real client lazily).

    Returns:
        The assembled Starlette application.

    Raises:
        ValueError: when an explicit default is not a supported value.
    """
    if default_brand not in SUPPORTED_BRANDS:
        raise ValueError(f"Unsupported presentation brand: {default_brand}; expected one of {SUPPORTED_BRANDS}")
    ensure_chat_assets(CHAT_DIR)
    index_html = (CHAT_DIR / "index.html").read_text(encoding="utf-8")
    index_html = index_html.replace("__A2AT_DEFAULT_BRAND__", default_brand)
    # The page ships the Chinese template; let it hide that copy before the first paint when
    # the process language is different. The client applies the real copy after /api/meta.
    index_html = index_html.replace("__A2AT_LANGUAGE__", config.language)
    validate_bind_security(bind_host, config.auth_token, allow_insecure=allow_insecure_bind)
    if catalog is None:
        from ossagent.scenarios.catalog import DemoRunCatalog

        catalog = DemoRunCatalog.from_config(config)
    resolved_catalog: RunCatalog = catalog
    scenario_names = resolved_catalog.names
    advertised_protocols = tuple(
        candidate for candidate in (protocols or (protocol,)) if candidate in DEMO_PROTOCOLS
    ) or (PROTOCOL_A2A_T,)
    resolved_protocol = protocol if protocol in advertised_protocols else advertised_protocols[0]

    def _scenarios_for(candidate: str) -> tuple[str, ...]:
        """Return the scenarios the page may offer for one advertised protocol."""
        if candidate == PROTOCOL_PURE:
            names = PURE_PROTOCOL_SCENARIOS
        else:
            names = scenario_names
        return tuple(name for name in names if name in scenario_names)

    scenarios_by_protocol = {candidate: _scenarios_for(candidate) for candidate in advertised_protocols}
    active_scenarios = tuple(
        name for name in scenario_names if any(name in names for names in scenarios_by_protocol.values())
    )
    if not active_scenarios:
        active_scenarios = tuple(scenario_names)
    resolved_default_scenario = resolve_default(default_scenario, active_scenarios, active_scenarios[0], "scenario")
    resolved_default_mode = resolve_default(default_mode, UI_MODES, MODE_CONFIRM, "mode")
    config_transport = config.transport if config.transport in SUPPORTED_TRANSPORTS else SUPPORTED_TRANSPORTS[0]
    resolved_default_transport = resolve_default(
        default_transport, SUPPORTED_TRANSPORTS, config_transport, "transport"
    )
    config_discovery = (
        config.discovery if config.discovery in SUPPORTED_DISCOVERY_MODES else SUPPORTED_DISCOVERY_MODES[0]
    )
    resolved_default_discovery = resolve_default(
        default_discovery, SUPPORTED_DISCOVERY_MODES, config_discovery, "discovery"
    )
    # One agent serves both request forms, but the deployment decides the hop: A2A-T calls the
    # vendor EMS directly (or discovers an external A2A server), while standard A2A does the same.
    # The hop is deployment-level and validated at startup.
    resolved_ems = (config.discovery == DISCOVERY_EMS) if ems_enabled is None else ems_enabled
    pure_hop_ems = config.pure_hop == PURE_HOP_EMS
    if pure_hop_ems and not resolved_ems:
        raise ValueError(
            "A2AT_SAMPLE_PURE_HOP=ems requires the ems discovery; a direct standard-A2A client "
            "has no vendor endpoint to discover"
        )
    protocol_defaults: dict[str, dict[str, str]] = {
        PROTOCOL_A2A_T: {
            "discovery": DISCOVERY_EMS if resolved_ems else DISCOVERY_DIRECT,
            # The launcher pins the EMS transport: a real vendor run uses webhook.
            "transport": resolved_default_transport,
        },
        PROTOCOL_PURE: {
            "discovery": DISCOVERY_EMS if pure_hop_ems else DISCOVERY_DIRECT,
            # Both hops follow the deployment transport: the RAN peer pushes status updates
            # over webhook.
            "transport": resolved_default_transport,
        },
    }
    resolved_intent_mode = (
        config.intent_mode if config.intent_mode in SUPPORTED_INTENT_MODES else SUPPORTED_INTENT_MODES[0]
    )
    start_defaults = StartRunDefaults(
        scenario=resolved_default_scenario,
        mode=resolved_default_mode,
        protocol=resolved_protocol,
        transport=resolved_default_transport,
        discovery=resolved_default_discovery,
        intent_mode=resolved_intent_mode,
        protocol_defaults=protocol_defaults,
        scenarios_by_protocol=scenarios_by_protocol,
        scenario_names=scenario_names,
        config=config,
        client_store=client_store,
    )
    resolved_intent_review = True if intent_review is None else intent_review
    # One decision session service per UI process: construction opens SQLite and the first
    # operation runs the schema script, so paying it per run was pure duplication.
    from ossagent.negotiation.adapters import DecisionSessions

    decision_sessions = DecisionSessions(config.client_db_path)

    async def default_factory(
        resolved_config: SampleConfig,
        scenario: str,
        mode: str,
        transport: str,
        discovery: str,
        *,
        protocol: str = PROTOCOL_A2A_T,
        run_id: str = "",
        prepared_task_t: str | None = None,
        prepared_filled: Mapping[str, object] | None = None,
        pure_reply_source: str = "",
    ) -> ClientRuntimeLike:
        """Build the real client runtime with the app's source ``.env``."""
        from ossagent.composition import build_ossagent_runtime

        return await build_ossagent_runtime(
            resolved_config,
            scenario,
            mode,
            transport,
            discovery,
            protocol=protocol,
            run_id=run_id,
            env_path=env_path,
            prepared_task_t=prepared_task_t,
            prepared_filled=prepared_filled,
            pure_reply_source=pure_reply_source,
            decision_sessions=decision_sessions,
        )

    resolved_runs_dir = runs_dir or Path(config.runs_dir)
    manager = RunManager(
        config=config,
        runtime_factory=runtime_factory or default_factory,
        catalog=resolved_catalog,
        runs_dir=resolved_runs_dir,
        store=client_store,
        memory_turns=memory_turns,
        intent_review=resolved_intent_review,
        metrics_grace_seconds=metrics_grace_seconds,
        poll_runtime_factory=build_poll_runtime,
    )
    # Install the run-id router before any run is built. Uvicorn also runs the lifespan, but the
    # ASGI test client may not, and an in-process server already emits on its own thread.
    set_global_sink(manager.route_external_span)
    # One catalog instance is shared by the tester console. The process language resolves each
    # case's bilingual ``name`` once, at snapshot build time.
    case_catalog = CaseCatalog(language=config.language)
    # The tester report reads traces from the same backend the client exports to, with the same
    # credentials. The sample's `.env` is above the runs directory, so passing the loaded config
    # avoids making the vendored reader rediscover them.
    trace_config: TraceExportConfig | None = None
    if config.trace_backend == "langsmith":
        if config.langsmith_configured:
            try:
                trace_config = load_langsmith_config(config)
            except LangSmithConfigError as exc:
                _LOGGER.warning("LangSmith trace fetch disabled: %s", exc)
                trace_config = None
    elif config.langfuse_public_key and config.langfuse_secret_key:
        try:
            trace_config = load_langfuse_config(
                host=config.langfuse_base_url,
                public_key=config.langfuse_public_key,
                secret_key=config.langfuse_secret_key,
            )
        except LangfuseConfigError as exc:
            _LOGGER.warning("Langfuse trace fetch disabled: %s", exc)
            trace_config = None
    tester_routes, tester_batches = build_tester_routes(
        runs=manager,
        protocols=advertised_protocols,
        scenarios_by_protocol=scenarios_by_protocol,
        protocol_defaults=protocol_defaults,
        server_url=server_url,
        server_auth_token=config.server_auth_token,
        runs_dir=resolved_runs_dir,
        client_db_path=config.client_db_path,
        ems_enabled=resolved_ems,
        language=config.language,
        model_mode=config.model_mode,
        model_label=config.model_label,
        metrics_grace_seconds=metrics_grace_seconds,
        prompt_client=tester_prompt_client,
        catalog=case_catalog,
        # The SDK stages must read the same .env the run runtime reads; otherwise the preflight
        # and the run can resolve different models and disagree on the same request.
        env_path=env_path,
        pure_hop=config.pure_hop,
        trace_config=trace_config,
    )
    # The status page is process-wide: it must see every browser's batches, so it reads the same
    # tester manager the owner-filtered console uses.
    status_routes = build_status_routes(batches=tester_batches)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None, None]:
        del app
        _LOGGER.info(
            "web ui starting: language=%s model_mode=%s client_db=%s",
            config.language,
            config.model_mode,
            config.client_db_path or "memory",
        )
        # A run whose remote Task is still executing survives the restart; only runs without one
        # are marked interrupted. This must be the first store operation of the process.
        recovered = await manager.recover_runs()
        if recovered:
            _LOGGER.info("recovered %d long-running run(s)", recovered)
        # Apply the decision-session retention window before the first run of this process.
        await manager.sweep_sessions()
        if config.discovery == DISCOVERY_EMS and config.transport == TRANSPORT_WEBHOOK:
            # Bind the process-level callback receiver now. A public URL pins the port, so a
            # collision can only fail; discovering it here reports it at startup instead of after
            # the operator has already approved a run. Later runs reuse this same instance.
            from ossagent.a2a.webhook import get_shared_webhook

            shared_webhook = await get_shared_webhook(config)
            _LOGGER.info("webhook receiver ready: push_url=%s", shared_webhook.url)
        # Producers that emit from another thread/task (e.g. an in-process server) cannot see a
        # run-local sink; route their spans by the run id they carry.
        set_global_sink(manager.route_external_span)
        try:
            yield
        finally:
            set_global_sink(None)
            await tester_batches.shutdown()
            await manager.shutdown()
            # The callback receiver is process-owned, not run-owned; release its port on shutdown.
            from ossagent.a2a.webhook import close_shared_webhooks

            await close_shared_webhooks()
            _LOGGER.info("web ui stopped")

    meta_payload = {
        "language": config.language,
        "modelMode": config.model_mode,
        "modelLabel": config.model_label,
        "scenarios": list(active_scenarios),
        "scenarioRequests": {
            name: scenario_request(resolved_catalog, name, config.language) for name in active_scenarios
        },
        # The presentation can list running Tasks only when the client talks to the real EMS; a
        # direct external server has no vendor task list endpoint.
        "emsTasksEnabled": config.discovery == DISCOVERY_EMS,
        "modifyRequest": modify_request(config, config.language),
        "modes": list(UI_MODES),
        "protocol": resolved_protocol,
        "protocols": list(advertised_protocols),
        "scenariosByProtocol": {name: list(names) for name, names in scenarios_by_protocol.items()},
        "protocolDefaults": protocol_defaults,
        "pureScenarios": list(PURE_PROTOCOL_SCENARIOS),
        "defaultProtocol": resolved_protocol,
        "transports": list(SUPPORTED_TRANSPORTS),
        "discoveries": list(SUPPORTED_DISCOVERY_MODES),
        "defaultScenario": resolved_default_scenario,
        "defaultMode": resolved_default_mode,
        "defaultTransport": resolved_default_transport,
        "defaultDiscovery": resolved_default_discovery,
        "defaultIntentMode": resolved_intent_mode,
        "intentModes": list(SUPPORTED_INTENT_MODES),
        "defaultBrand": default_brand,
        "brands": list(SUPPORTED_BRANDS),
        "decisionMode": resolved_default_mode,
        "intentReview": resolved_intent_review and resolved_default_mode == "confirm",
        "metricsEnabled": config.client_db_path is not None,
        # The UI must keep its stream open at least as long as the backend grace window,
        # otherwise the server's last trace batch is posted to a closed subscriber.
        "finishedGraceMs": int(round(finished_grace_seconds * 1000)),
    }
    app = Starlette(
        routes=[
            *build_chat_routes(
                config=config,
                manager=manager,
                client_store=client_store,
                runs_dir=resolved_runs_dir,
                finished_grace_seconds=finished_grace_seconds,
                start_defaults=start_defaults,
                meta_payload=meta_payload,
                index_html=index_html,
            ),
            *tester_routes,
            *status_routes,
        ],
        lifespan=lifespan,
        middleware=(
            [
                Middleware(
                    BearerAuthMiddleware,
                    token=config.auth_token,
                    protected_prefixes=("/api/", "/metrics"),
                    # The trace ingest route carries the run-scoped local trace token instead of
                    # the user bearer; the handler still rejects a wrong or absent trace token.
                    public_path_patterns=(TRACE_INGEST_PATH_PATTERN,),
                    # The page copies ``?token=…`` into this cookie, so fetch and EventSource
                    # (which cannot set an Authorization header) carry the same token.
                    cookie_name=UI_TOKEN_COOKIE,
                )
            ]
            if config.auth_token
            else []
        )
        + [
            # An external caller that starts a run with a W3C ``traceparent`` makes that context
            # current, so the configured trace exporter joins the caller's trace instead of opening
            # an unrelated one. Browser requests carry no traceparent and are unaffected.
            Middleware(TracePropagationMiddleware)
        ],
    )
    install_health_routes(
        app,
        service="ran-energy-saving-web",
        checks={
            "client_store": lambda: sqlite_ready(config.client_db_path),
            "ui_assets": lambda: chat_assets_present(CHAT_DIR),
        },
    )
    install_metrics_route(app)
    app.state.run_manager = manager
    app.state.client_store = client_store
    app.state.config = config
    app.state.tester_batches = tester_batches
    return app




__all__ = ["CHAT_DIR", "create_app"]
