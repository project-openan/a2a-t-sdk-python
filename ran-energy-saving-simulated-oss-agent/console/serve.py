"""Standalone Web UI server, launched as a managed child by :mod:`run_demo`.

Serving the UI in its own process (instead of calling ``uvicorn.run`` inside the launcher) puts its
PID into the launcher state, so ``--stop`` and an abruptly killed launcher can no longer leave the
UI holding the port.

Usage (normally invoked by the launcher, not by hand):
    python -m console.serve --env-file <run/.env> --port 8080 --scenario night --mode auto
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
from pathlib import Path

from data_model.run_constants import (
    BRAND_ORANGE,
    DEMO_PROTOCOLS,
    PROTOCOL_A2A_NAME,
    PROTOCOL_A2A_T,
    PROTOCOL_MODE_BOTH,
    SUPPORTED_BRANDS,
    normalize_protocol_name,
)


class _TesterPollingAccessFilter(logging.Filter):
    """Hide the tester's once-a-second batch poll from uvicorn's access log.

    The console polls the batch detail while a batch runs. Without this filter every poll
    prints one access line per second, burying the launcher output. Batch commands (start,
    cancel, retry) and every other access line stay visible.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Return whether one log record should reach the access handler."""
        args = record.args
        if record.name != "uvicorn.access" or not isinstance(args, tuple) or len(args) < 3:
            return True
        method, path = str(args[1]), str(args[2])
        return not (method == "GET" and path.startswith("/api/tester/batches/"))


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser shared with the launcher."""
    from ossagent.scenarios.scenario import SUPPORTED_SCENARIO_NAMES
    from infra.config import SUPPORTED_DISCOVERY_MODES, SUPPORTED_TRANSPORTS
    from data_model.run_constants import SUPPORTED_MODES

    parser = argparse.ArgumentParser(description="Web UI server of the RAN energy-saving ADK sample.")
    parser.add_argument("--env-file", type=Path, required=True, help="per-run .env written by the launcher")
    parser.add_argument("--host", default="127.0.0.1", help="bind host")
    parser.add_argument("--port", type=int, required=True, help="bind port")
    parser.add_argument(
        "--scenario",
        default="night",
        choices=list(SUPPORTED_SCENARIO_NAMES),
        help="scenario preselected by the page (default: night)",
    )
    parser.add_argument(
        "--mode",
        default="confirm",
        choices=list(SUPPORTED_MODES),
        help="run decision mode; defaults to confirm for the presentation entry",
    )
    parser.add_argument("--transport", required=True, choices=list(SUPPORTED_TRANSPORTS))
    parser.add_argument(
        "--discovery",
        default=None,
        choices=list(SUPPORTED_DISCOVERY_MODES),
        help="run discovery default; the process .env value is used when omitted",
    )
    parser.add_argument(
        "--brand",
        default=BRAND_ORANGE,
        choices=list(SUPPORTED_BRANDS),
        help="presentation color theme (default: orange)",
    )
    parser.add_argument("--server-url", default="", help="A2A server base URL used for run forwarding")
    parser.add_argument("--allow-insecure-bind", action="store_true")
    parser.add_argument(
        "--protocol",
        default=PROTOCOL_MODE_BOTH,
        choices=[*DEMO_PROTOCOLS, PROTOCOL_A2A_NAME, PROTOCOL_MODE_BOTH],
        help="advertised interaction protocol (both by default; A2A-T / A2A for a single form)",
    )
    parser.add_argument(
        "--ems",
        action="store_true",
        help=(
            "the deployment uses the vendor EMS; the standard-A2A hop is owned by "
            "A2AT_SAMPLE_PURE_HOP (ems for the vendor, direct for an external A2A server)"
        ),
    )
    return parser


def run_ui(
    *,
    env_path: Path,
    ui_port: int,
    scenario: str,
    mode: str,
    transport: str,
    discovery: str | None = None,
    brand: str = BRAND_ORANGE,
    host: str = "127.0.0.1",
    server_url: str = "",
    allow_insecure_bind: bool = False,
    protocol: str = PROTOCOL_MODE_BOTH,
    ems: bool = False,
) -> int:
    """Serve the Web UI until interrupted, returning a process exit code."""
    protocol = normalize_protocol_name(protocol)
    import uvicorn
    from ossagent.scenarios.catalog import DemoRunCatalog
    from ossagent.store.adapters import SqliteClientStore
    from infra.config import load_config
    from infra.http_security import is_loopback
    from infra.logging_setup import configure_logging
    from infra.tracing.sdk import install_flush_at_exit

    from console.app import create_app

    configure_logging()
    config = load_config(env_path=env_path)
    install_flush_at_exit(config)
    client_store = SqliteClientStore(config.client_db_path) if config.client_db_path is not None else None
    protocols = DEMO_PROTOCOLS if protocol == PROTOCOL_MODE_BOTH else (protocol,)
    default_protocol = PROTOCOL_A2A_T if protocol == PROTOCOL_MODE_BOTH else protocol
    try:
        app = create_app(
            config,
            env_path=env_path,
            catalog=DemoRunCatalog.from_config(config),
            client_store=client_store,
            memory_turns=config.client_memory_turns,
            default_scenario=scenario,
            default_mode=mode,
            default_transport=transport,
            default_discovery=discovery,
            bind_host=host,
            default_brand=brand,
            server_url=server_url or None,
            allow_insecure_bind=allow_insecure_bind,
            protocol=default_protocol,
            protocols=protocols,
            ems_enabled=ems,
            # The server trace emitter flushes in batches; aggregate the persisted metrics after
            # the same short window the SSE stream uses to forward its last spans.
            metrics_grace_seconds=2.0,
        )
    except ValueError as exc:
        print(f"[ui] {exc}")
        return 2
    trace_enabled = bool(os.environ.get("A2AT_SAMPLE_TRACE_TOKEN", "").strip())
    print(
        f"[ui] Web UI on http://{host}:{ui_port} "
        f"(language={config.language}, model_mode={config.model_mode} [{config.model_label}], "
        f"provider={config.adk_model_provider}, "
        f"defaults: scenario={scenario}, mode={mode}, transport={transport}, "
        f"protocols={','.join(protocols)}, "
        f"server trace ingestion: {'enabled' if trace_enabled else 'disabled (no local token)'})"
    )
    print(f"[ui] tester console on http://{host}:{ui_port}/tester")
    if not is_loopback(host):
        try:
            lan_ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            lan_ip = "<your-lan-ip>"
        if config.auth_token:
            print(f"[ui] share on the LAN: http://{lan_ip}:{ui_port}/?token=<A2AT_SAMPLE_AUTH_TOKEN>")
        else:
            print(
                "[ui] WARNING: the Web UI is reachable on the LAN without a bearer token; "
                "anyone who can reach the port can start runs. Use only on a trusted network. "
                f"Share: http://{lan_ip}:{ui_port}/"
            )
    try:
        server_config = uvicorn.Config(app, host=host, port=ui_port, log_level="info")
        # Config configures uvicorn's loggers, so the filter is attached after they exist.
        logging.getLogger("uvicorn.access").addFilter(_TesterPollingAccessFilter())
        uvicorn.Server(server_config).run()
    except KeyboardInterrupt:
        print("\n[ui] Web UI stopped")
        return 130
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the launcher arguments and serve the UI."""
    args = _build_parser().parse_args(argv)
    return run_ui(
        env_path=args.env_file,
        ui_port=args.port,
        host=args.host,
        scenario=args.scenario,
        mode=args.mode,
        transport=args.transport,
        discovery=args.discovery,
        brand=args.brand,
        server_url=args.server_url,
        allow_insecure_bind=args.allow_insecure_bind,
        protocol=args.protocol,
        ems=args.ems,
    )


if __name__ == "__main__":
    raise SystemExit(main())
