#!/usr/bin/env python3
"""Launcher of the RAN energy-saving A2A-T sample (Web UI only).

The sample is an EMS client: a real vendor EMS is the default deployment, and
``--server-url`` plus ``--discovery direct`` point the same Web UI at an external A2A server.
The launcher resolves one configuration, writes the per-run ``.env``, starts ``console.serve`` as a
managed child, streams its output, and stops it when the run ends.

The Web UI is a managed child (``console.serve``), not ``uvicorn.run`` inside this process, so its
log stays on the terminal and a launcher killed abruptly leaves only one process to reclaim.
``--stop`` probes the configured UI port and stops the listener only when its command line proves
it is this instance's Web UI.

``PYTHONPATH`` points at the sample root; the legacy ``src/`` tree is never imported.

Every run gets its own ``.env`` (a copy of the sample's ``.env``, or ``env.example`` when no
``.env`` exists, with the run-level keys overridden) in a temporary run directory, so the shared
configuration is never mutated. Language and model mode are process-level: they are written into
the run ``.env`` and into the child environment (design D18).

Usage:
    python run_demo.py
    python run_demo.py --mode manual
    python run_demo.py --transport sse
    python run_demo.py --ui-port 8080 --language zh-CN
    python run_demo.py --discovery direct --server-url http://127.0.0.1:8000
    python run_demo.py --stop
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Final, TextIO
from urllib.parse import urlsplit

from dotenv import dotenv_values
from infra.config import (
    DEFAULT_UI_PORT,
    DEFAULT_WEBHOOK_PORT,
    DISCOVERY_EMS,
    PURE_HOP_EMS,
    PURE_HOP_ENV_KEY,
    PURE_MESSAGE_MODE_ENV_KEY,
    SUPPORTED_PURE_HOPS,
    SUPPORTED_PURE_MESSAGE_MODES,
    merge_sample_process_env,
)
from data_model.run_constants import (
    DEMO_PROTOCOLS,
    PROTOCOL_A2A_NAME,
    PROTOCOL_A2A_T,
    PROTOCOL_MODE_BOTH,
    normalize_protocol_name,
)
from infra.tracing.sdk import sdk_child_env

#: The sample directory owns ``runs/`` and the SDK path; the launcher sits at its root.
CASE_DIR = Path(__file__).resolve().parent
#: Launcher directory (logs, per-run .env). A second instance sets a different value so
#: ``--stop`` only touches its own Web UI.
RUN_DIR = Path(os.environ.get("A2AT_SAMPLE_RUN_DIR") or Path(tempfile.gettempdir()) / "a2at-ran-energy-saving-adk")
#: Data directory (transcripts, sqlite stores, EMS wire logs, Web UI history). It defaults to the
#: sample's ``runs/`` and is also written into the per-run .env as ``A2AT_SAMPLE_RUNS_DIR``.
RUNS_DIR = Path(os.environ.get("A2AT_SAMPLE_RUNS_DIR") or CASE_DIR / "runs")
CLIENT_DB_PATH = RUNS_DIR / "client-state.sqlite3"

#: Source ``.env`` candidates, in resolution order. The sample is its own project root.
ENV_CANDIDATES = (CASE_DIR / ".env", CASE_DIR / "env.example")

#: Webhook TLS files whose relative source paths are anchored to the sample root in the run ``.env``
#: (the child processes run from ``RUN_DIR``, where relative paths do not resolve).
_TLS_PATH_KEYS = (
    "A2AT_SAMPLE_WEBHOOK_TLS_CERT",
    "A2AT_SAMPLE_WEBHOOK_TLS_KEY",
    # The child processes run from RUN_DIR, where a relative CA bundle does not exist.
    "A2AT_SAMPLE_CA_BUNDLE",
)

UI_MODULE = "console.serve"

DEFAULT_UI_HOST = "127.0.0.1"


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    """Return whether a TCP port accepts a connection."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


def _probe_host(bind_host: str) -> str:
    """Return the host used to probe a port bound to ``bind_host``."""
    return "127.0.0.1" if bind_host in ("", "0.0.0.0", "::") else bind_host


def _wait_port(
    port: int,
    timeout: float,
    proc: subprocess.Popen[str] | None = None,
    host: str = "127.0.0.1",
) -> bool:
    """Wait until a port accepts connections, failing fast when the child exits."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        if _port_open(port, host):
            return True
        time.sleep(0.3)
    return False


def _source_env_path() -> Path | None:
    """Return the first existing source ``.env`` (or ``env.example``)."""
    for candidate in ENV_CANDIDATES:
        if candidate.exists():
            return candidate
    return None


def _explicit_env_path(value: str) -> Path:
    """Resolve an explicitly selected configuration file against the current directory."""
    path = Path(value).expanduser()
    return path if path.is_absolute() else Path.cwd() / path


def _env_file_argument(argv: list[str]) -> str:
    """Return ``--env-file`` from raw argv before argparse builds the environment defaults."""
    for index, token in enumerate(argv):
        if token == "--env-file" and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith("--env-file="):
            return token.partition("=")[2]
    return ""


def _resolve_source_env(explicit: str) -> tuple[Path | None, str | None]:
    """Return the selected configuration file and an error message when it is missing."""
    if not explicit:
        return _source_env_path(), None
    path = _explicit_env_path(explicit)
    if not path.is_file():
        return None, f"configuration file not found: {path}"
    return path, None


def _read_env(path: Path) -> dict[str, str]:
    """Read one dotenv file as plain string values, with python-dotenv's quoting rules.

    This is the launcher's only .env parser, and its values are written back into the per-run
    .env *and* exported into ``os.environ`` (see :func:`_export_observability_env`). It therefore
    has to parse exactly like :mod:`infra.config` and :mod:`infra.sdk_env`, which use
    ``dotenv_values``: a hand-rolled ``key=value`` split kept the surrounding quotes, so a
    quoted ``LANGFUSE_SECRET_KEY`` reached every child as a 44-character credential and Langfuse
    answered HTTP 401 "Invalid credentials" for a key that looked correct everywhere.
    """
    if not path.exists():
        return {}
    return {
        str(key): str(value)
        for key, value in dotenv_values(path).items()
        if key is not None and value is not None
    }


def _env_str(values: dict[str, str], key: str, default: str = "") -> str:
    """Resolve one string value: shell environment, then the source .env, then a default."""
    return os.environ.get(key) or values.get(key) or default


def _env_int(values: dict[str, str], key: str, default: int) -> int:
    """Resolve one integer value with a readable failure (shell environment first)."""
    raw = _env_str(values, key, str(default))
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"[run_demo] invalid integer for {key}: {raw}") from exc


def _env_truthy(values: dict[str, str], key: str) -> bool:
    """Return whether one flag is set to a truthy value (shell environment first)."""
    return _env_str(values, key, "").strip().lower() in {"1", "true", "yes", "on"}


def _callback_url_port_error(
    key: str,
    url: str,
    bind_port: int,
    *,
    allow_mismatch: bool,
) -> str | None:
    """Return an error when one callback URL names a port different from its receiver.

    A URL without an explicit port is treated as a gateway address and left alone; the explicit
    escape hatch covers a NAT/gateway that maps a different external port to the local receiver.
    """
    if not url or bind_port <= 0 or allow_mismatch:
        return None
    try:
        port = urlsplit(url).port
    except ValueError:
        return f"[run_demo] {key} is not a valid URL: {url}"
    if port is not None and port != bind_port:
        return (
            f"[run_demo] {key} port {port} does not match the receiver port {bind_port}; "
            "fix the URL or set A2AT_SAMPLE_ALLOW_CALLBACK_PORT_MISMATCH=1 when a gateway/NAT "
            "maps a different external port."
        )
    return None


def _ui_port_default(values: dict[str, str]) -> int:
    """Return the ``--ui-port`` default: ``A2AT_SAMPLE_UI_PORT``, else ``8080``."""
    return _env_int(values, "A2AT_SAMPLE_UI_PORT", DEFAULT_UI_PORT)


def _ui_host_default(values: dict[str, str]) -> str:
    """Return the ``--ui-host`` default: ``A2AT_SAMPLE_UI_HOST``, else ``127.0.0.1``."""
    return _env_str(values, "A2AT_SAMPLE_UI_HOST", DEFAULT_UI_HOST)


def _warm_live_model(config: object) -> None:
    """Prime the live model endpoint before the first demo turn.

    A cold OpenAI-compatible endpoint can take tens of seconds on its first call; that delay lands
    on the Task-T validation and looks like the demo is stuck. One tiny completion at startup
    keeps the first visible step on the normal path. Failures are ignored: the run itself still
    reports the real error.
    """
    import httpx

    base = str(getattr(config, "adk_model_api_base", ""))
    if not base:
        return
    model = str(getattr(config, "adk_model_name", "")).removeprefix("openai/")
    if not model:
        return
    key = str(getattr(config, "adk_model_api_key", ""))
    headers = {"authorization": f"Bearer {key}"} if key else {}
    try:
        response = httpx.post(
            f"{base.rstrip('/')}/chat/completions",
            json={
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
            },
            headers=headers,
            timeout=8.0,
        )
        response.raise_for_status()
        print("[run_demo] live model warm-up completed")
    except Exception as exc:  # noqa: BLE001 - warm-up must never block the demo
        print(f"[run_demo] live model warm-up skipped: {exc}")


def _child_env(
    language: str,
    extra: dict[str, str] | None = None,
    *,
    exclude: tuple[str, ...] = (),
) -> dict[str, str]:
    """Return the environment of the child processes (sample root on ``PYTHONPATH``).

    ``exclude`` drops keys inherited from this process before ``extra`` is applied. A child that
    owns its own callback receiver must not inherit the launcher's UI callback: process env wins
    over the per-run ``.env`` in ``infra.config``, so an inherited value would silently override
    the child's own one.
    """
    env = os.environ.copy()
    for key in exclude:
        env.pop(key, None)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(CASE_DIR) + (os.pathsep + existing if existing else "")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["A2AT_LANGUAGE"] = language
    env["A2AT_SAMPLE_RUN_DIR"] = str(RUN_DIR)
    if extra:
        env.update(extra)
    return env


#: Prefixes/exact keys of the OTel/Langfuse configuration the SDK reads from the *process*
#: environment. Children inherit os.environ, so keys selected by ``--env-file`` must be exported
#: here or the server-side exporter never starts.
_OBSERVABILITY_ENV_PREFIXES: Final[tuple[str, ...]] = (
    "OTEL_",
    "LANGSMITH_",
    "LANGFUSE_",
    "A2AT_OBSERVABILITY_",
    "A2AT_TRACE_",
    "A2AT_METRIC_",
    "A2AT_LOG_",
    "A2AT_EXPORTER_",
    "A2AT_EXTRACT_",
    "A2AT_LOGS_",
    "A2AT_SERVICE_NAME",
)


def _export_observability_env(values: dict[str, str]) -> None:
    """Expose the selected file's OTel/Langfuse settings to child processes.

    A shell export still wins; a key that is only in the configuration file is copied into the
    launcher environment because the SDK observability reads ``os.getenv`` rather than the file.
    """
    for key, value in values.items():
        if key in os.environ:
            continue
        if key.startswith(_OBSERVABILITY_ENV_PREFIXES):
            os.environ[key] = value


def _apply_ca_bundle(ca_bundle: str) -> tuple[str, ...]:
    """Export the sample CA bundle to every outbound HTTPS stack of the launcher.

    ``requests``, ``httpx`` and the two OTel/tester keys are read from the process environment, so
    one call here reaches the UI and RAN Agent children through ``os.environ`` inheritance. An
    explicitly exported variable wins, keeping a partial override possible.
    """
    if not ca_bundle:
        return ()
    from infra.config import export_ca_bundle_env

    applied = export_ca_bundle_env(ca_bundle)
    print(
        f"[run_demo] CA bundle {ca_bundle} exported as "
        f"{', '.join(applied) if applied else 'nothing (already set)'}"
    )
    return applied


#: Per-process OTel service name.
SDK_SERVICE_UI = "ran-energy-saving-ui"


def _process_observability_env(config: Any, process: str) -> dict[str, str]:
    """Return the A2A-T SDK observability env of the Web UI child.

    ``local`` (the default) adds nothing. ``both`` enables the SDK decorators in the UI process.
    """
    if process != "ui":
        raise ValueError(f"unknown process for SDK observability: {process}")
    return sdk_child_env(config, service_name=SDK_SERVICE_UI)


def _write_run_env(
    *,
    source: Path | None,
    language: str,
    model_mode: str,
    discovery: str,
    transport: str,
    webhook_port: int,
    webhook_host: str | None = None,
    protocol: str = PROTOCOL_A2A_T,
    intent_mode: str | None = None,
    pure_message_mode: str | None = None,
    pure_hop: str | None = None,
    extra: dict[str, str] | None = None,
) -> Path:
    """Write the per-run ``.env`` and return its path."""
    values = _read_env(source) if source is not None else {}
    # Precedence: CLI arguments > shell environment > source .env > defaults. The launcher's CLI
    # values are written below, so the shell overlay happens first; every sample-prefixed export
    # (model endpoints included) survives into the per-run file read by the children and the SDK.
    values = merge_sample_process_env(values)
    values.update(
        {
            "A2AT_LANGUAGE": language,
            "A2AT_SAMPLE_MODEL_MODE": model_mode,
            "A2AT_SAMPLE_DISCOVERY": discovery,
            "A2AT_SAMPLE_TRANSPORT": transport,
            "A2AT_SAMPLE_WEBHOOK_HOST": (webhook_host or values.get("A2AT_SAMPLE_WEBHOOK_HOST") or "127.0.0.1"),
            "A2AT_SAMPLE_WEBHOOK_PORT": str(webhook_port),
            "A2AT_SAMPLE_PROTOCOL_MODE": protocol,
            "A2AT_SAMPLE_RUNS_DIR": str(RUNS_DIR),
            "A2AT_SAMPLE_RUN_DIR": str(RUN_DIR),
            "A2AT_SAMPLE_CLIENT_DB": str(CLIENT_DB_PATH),
        }
    )
    if intent_mode:
        values["A2AT_SAMPLE_INTENT_MODE"] = intent_mode
    if pure_message_mode:
        values[PURE_MESSAGE_MODE_ENV_KEY] = pure_message_mode
    if pure_hop:
        values[PURE_HOP_ENV_KEY] = pure_hop
    if extra:
        values.update(extra)
    for key in _TLS_PATH_KEYS:
        path = values.get(key)
        if path and not Path(path).is_absolute():
            # Relative certificate paths are resolved against the sample root here: the client
            # runs from the run directory, where they do not exist.
            values[key] = str(CASE_DIR / path)
    text = "\n".join(f"{key}={value}" for key, value in values.items()) + "\n"
    env_path = RUN_DIR / ".env"
    env_path.write_text(text, encoding="utf-8", newline="\n")
    try:  # best effort: keep the copied config (may carry an API key) owner-only
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    return env_path


def _pid_alive(pid: int) -> bool:
    """Return whether ``pid`` is still running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                check=False,
                capture_output=True,
            )
        except OSError:
            return True
        if result.returncode != 0:
            return True
        # ``tasklist`` follows the console code page (e.g. GBK), so match the ASCII PID bytes
        # instead of decoding the whole line.
        marker = f'","{pid}"'.encode("ascii")
        return any(marker in line for line in result.stdout.splitlines())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie is not running any more; it only waits to be reaped by its parent. Counting it as
    # alive would make ``--stop`` report a kill that already happened.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return True
    try:
        return stat.rsplit(")", 1)[1].split()[0] != "Z"
    except IndexError:
        return True


def _wait_pid_exit(pid: int, timeout: float) -> bool:
    """Wait until ``pid`` exits; return whether it did."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def _stop_pids(pids: list[int]) -> int:
    """Terminate the recorded background processes and return how many actually exited.

    PIDs that are already gone are not counted, so the printed ``stopped N`` never claims a
    kill that did not happen (the previous implementation counted attempts).
    """
    stopped = 0
    for pid in dict.fromkeys(pids):
        if not _pid_alive(pid):
            continue
        try:
            if os.name == "nt":
                result = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if result.returncode == 0 and _wait_pid_exit(pid, 3.0):
                    stopped += 1
            else:
                os.kill(pid, signal.SIGTERM)
                if not _wait_pid_exit(pid, 3.0):
                    os.kill(pid, signal.SIGKILL)
                if _wait_pid_exit(pid, 2.0):
                    stopped += 1
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return stopped


def _listener_pids(port: int) -> list[int]:
    """Return the PIDs listening on a TCP ``port`` (best effort, platform-specific)."""
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            return []
        pids: list[int] = []
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) < 5 or fields[0].upper() != "TCP" or fields[3].upper() != "LISTENING":
                continue
            if fields[1].rsplit(":", 1)[-1] != str(port):
                continue
            try:
                pids.append(int(fields[4]))
            except ValueError:
                continue
        return list(dict.fromkeys(pids))
    if shutil.which("lsof"):
        result = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return [int(token) for token in result.stdout.split() if token.isdigit()]
    if shutil.which("ss"):
        result = subprocess.run(
            ["ss", "-ltnpH"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        pids = []
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) < 4 or not fields[3].endswith(f":{port}"):
                continue
            pids.extend(int(match) for match in re.findall(r"pid=(\d+)", line))
        return list(dict.fromkeys(pids))
    return []


def _process_command_line(pid: int) -> str:
    """Return the command line of ``pid``, or an empty string when it cannot be read."""
    if os.name == "nt":
        try:
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f'(Get-CimInstance Win32_Process -Filter "ProcessId={pid}").CommandLine',
                ],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            return ""
        return result.stdout.strip()
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        raw = b""
    if raw:
        return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout.strip()


def _comparable_command_text(command: str) -> str:
    """Return a command line with quoting and path separators normalized for comparison."""
    text = command.replace('"', "").replace("\\", "/")
    return text.casefold() if os.name == "nt" else text


def _is_instance_ui(pid: int, port: int) -> bool:
    """Return whether ``pid`` is the Web UI *this* launcher instance started on ``port``.

    "The command line names ``console.serve``" only proves the process belongs to this sample,
    not to this instance: a second instance on the same machine runs the same modules with the
    same command line. The managed UI child is spawned with ``--env-file <RUN_DIR>/.env``, and
    that per-run file path names the launcher directory, so it is the ownership proof.
    """
    del port
    command = _process_command_line(pid)
    if not command or UI_MODULE not in command:
        return False
    run_env_file = _comparable_command_text(str(RUN_DIR / ".env"))
    return run_env_file in _comparable_command_text(command)


def _show_tail(path: Path) -> None:
    """Print the tail of one child log."""
    if path.exists():
        print(f"--- {path} (tail) ---")
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]:
            print(line)


def _pump_pipe(stream: TextIO, log_handle: TextIO) -> None:
    """Echo a child's merged output pipe to the terminal and the log file in real time."""
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            sys.stdout.write(line)
            sys.stdout.flush()
            log_handle.write(line)
            log_handle.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _preflight(python: str, source_env: Path | None) -> bool:
    """Check the source configuration and the runtime dependencies."""
    if source_env is None:
        print("[run_demo] no source .env found; copy env.example to .env in the sample root")
        return False
    check = subprocess.run(
        [
            python,
            "-c",
            "import a2a, a2a_t, google.adk, sse_starlette, starlette, uvicorn",
        ],
        cwd=str(CASE_DIR),
        env=_child_env("en-US"),
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode != 0:
        print(f"[run_demo] '{python}' is missing the sample dependencies.")
        print(f"           Run:  cd {CASE_DIR}  &&  uv sync")
        print(f"           or:   cd {CASE_DIR}  &&  pip install -e .")
        return False
    return True


def _wait_ui(proc: subprocess.Popen[str]) -> int:
    """Block until the managed Web UI child exits and return its (normalized) exit code."""
    try:
        while proc.poll() is None:
            time.sleep(0.2)
    except KeyboardInterrupt:
        raise
    return 0 if proc.returncode == 0 else 1


def _build_parser(
    default_ui_port: int = DEFAULT_UI_PORT,
    default_ui_host: str = DEFAULT_UI_HOST,
    values: dict[str, str] | None = None,
    env_file_default: str = "",
) -> argparse.ArgumentParser:
    """Build the CLI parser of the new launcher.

    Args:
        default_ui_port: default of ``--ui-port``, resolved from ``A2AT_SAMPLE_UI_PORT`` by the
            caller (``8080`` when the key is absent).
        default_ui_host: default of ``--ui-host``, resolved from ``A2AT_SAMPLE_UI_HOST`` by the
            caller (``127.0.0.1`` when the key is absent).
        values: source ``.env`` values; a shell export wins over them for the defaults that have
            an environment key (precedence: CLI argument > shell > ``.env``).
    """
    env = values or {}
    from ossagent.composition.wiring.client_runtime import SUPPORTED_MODES
    from infra.config import (
        SUPPORTED_DISCOVERY_MODES,
        SUPPORTED_INTENT_MODES,
        SUPPORTED_TRANSPORTS,
    )
    from data_model.run_constants import BRAND_ORANGE, SUPPORTED_BRANDS, SUPPORTED_LANGUAGES

    cli_modes = list(SUPPORTED_MODES)
    parser = argparse.ArgumentParser(description="Non-blocking launcher of the RAN energy-saving ADK sample.")
    parser.add_argument(
        "--env-file",
        default=env_file_default,
        metavar="PATH",
        help=(
            "configuration file to load (default: $A2AT_SAMPLE_ENV_FILE, then the sample .env). "
            "Use one file per launch script instead of waiting for the launcher to guess"
        ),
    )
    parser.add_argument(
        "--mode",
        default="confirm",
        choices=cli_modes,
        help=(
            "client decision mode: confirm (agent recommends, engineer confirms in the Web UI; "
            "default), auto (ADK agent) or manual (the engineer decides in the Web UI); the "
            "scripted tester always runs in auto"
        ),
    )
    parser.add_argument(
        "--protocol",
        default=_env_str(env, "A2AT_SAMPLE_PROTOCOL_MODE", "") or None,
        choices=[*DEMO_PROTOCOLS, PROTOCOL_A2A_NAME, PROTOCOL_MODE_BOTH],
        help=(
            "interaction protocol: both (one Web UI with the A2A-T/A2A switch; the default), "
            "A2A-T (Task-T + Negotiation-T), or A2A (standard A2A Task INPUT_REQUIRED "
            "continuation, no A2A-T extension)"
        ),
    )
    parser.add_argument(
        "--transport",
        default=_env_str(env, "A2AT_SAMPLE_TRANSPORT", "") or None,
        choices=list(SUPPORTED_TRANSPORTS),
        help=(
            "event transport (default: A2AT_SAMPLE_TRANSPORT, else webhook; SSE stays available "
            "as an explicit external-server override)"
        ),
    )
    parser.add_argument(
        "--pure-message-mode",
        default=_env_str(env, PURE_MESSAGE_MODE_ENV_KEY, "") or None,
        choices=list(SUPPORTED_PURE_MESSAGE_MODES),
        help=(
            "RPC method of the standard A2A request form (default: auto, follows the peer "
            "AgentCard's streaming capability; send/stream are explicit conformance overrides "
            "for tests)"
        ),
    )
    parser.add_argument(
        "--pure-hop",
        default=_env_str(env, PURE_HOP_ENV_KEY, "") or None,
        choices=list(SUPPORTED_PURE_HOPS),
        help=(
            "Hop of the standard A2A request form: direct (engineer UI -> external A2A server) "
            "or ems (call the vendor EMS directly, so a plain Create/Modify/answer sequence "
            "addresses the vendor's own Task; requires EMS discovery); deployment-level"
        ),
    )
    parser.add_argument(
        "--webhook-host",
        default=None,
        help=(
            "host the real EMS uses to reach the webhook receiver; use a reachable LAN address "
            "(default: the source .env A2AT_SAMPLE_WEBHOOK_HOST or 127.0.0.1)"
        ),
    )
    parser.add_argument(
        "--discovery",
        default=_env_str(env, "A2AT_SAMPLE_DISCOVERY", DISCOVERY_EMS),
        choices=list(SUPPORTED_DISCOVERY_MODES),
        help=(
            "server discovery: ems (default) or direct (an external A2A server that publishes "
            "/.well-known/agent-card.json; pair with --server-url)"
        ),
    )
    parser.add_argument(
        "--ems",
        action="store_true",
        help=(
            "force EMS discovery for this launch (compatibility flag; EMS is already the "
            "default) and use A2AT_SAMPLE_EMS_* from the source .env"
        ),
    )
    parser.add_argument(
        "--language",
        default=_env_str(env, "A2AT_LANGUAGE", "en-US"),
        choices=list(SUPPORTED_LANGUAGES),
        help="process-level language of the Web UI and client (default: en-US)",
    )
    parser.add_argument(
        "--intent-mode",
        default=None,
        choices=list(SUPPORTED_INTENT_MODES),
        help=(
            "operator intent handling: processed (business intent layer, default from "
            "A2AT_SAMPLE_INTENT_MODE) or raw (send the operator text directly)"
        ),
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        default=True,
        help="serve the Web UI (the launcher always does; kept for existing launch scripts)",
    )
    parser.add_argument(
        "--brand",
        default=_env_str(env, "A2AT_SAMPLE_UI_BRAND", BRAND_ORANGE),
        choices=list(SUPPORTED_BRANDS),
        help=("presentation color theme: orange (reference demo) or huawei (default: A2AT_SAMPLE_UI_BRAND or orange)"),
    )
    parser.add_argument(
        "--ui-port",
        type=int,
        default=default_ui_port,
        help=f"bind port of the Web UI (default: {default_ui_port}; A2AT_SAMPLE_UI_PORT)",
    )
    parser.add_argument(
        "--ui-host",
        default=default_ui_host,
        help=(
            f"bind host of the Web UI (default: {default_ui_host}; A2AT_SAMPLE_UI_HOST). "
            "Use 0.0.0.0 to expose it on all interfaces."
        ),
    )
    parser.add_argument(
        "--server-url",
        default=_env_str(env, "A2AT_SAMPLE_SERVER_URL", ""),
        help=(
            "A2A server base URL the Web UI uses for run forwarding; defaults to the vendor "
            "EMS surface (A2AT_SAMPLE_SERVER_URL)"
        ),
    )
    parser.add_argument(
        "--allow-insecure-bind",
        action="store_true",
        help=(
            "allow --ui-host on a non-loopback address without A2AT_SAMPLE_AUTH_TOKEN "
            "(trusted-LAN demo only; anyone who can reach the port can start runs)"
        ),
    )
    parser.add_argument("--keep-logs", action="store_true", help="keep the temporary run directory (logs/.env)")
    parser.add_argument(
        "--stop",
        action="store_true",
        help="stop this instance's orphaned Web UI on the configured UI port and exit",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="seconds to wait for the UI port")
    return parser


def _stop_requested(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int | None:
    """Handle ``--stop`` and return its exit code, or ``None`` when the run should continue."""
    del parser
    if not args.stop:
        return None
    ui_port = args.ui_port
    probe_host = _probe_host(args.ui_host)
    if not _port_open(ui_port, probe_host):
        print(f"[run_demo] nothing to stop on UI port {ui_port}")
        return 0
    listeners = _listener_pids(ui_port)
    owners = [pid for pid in listeners if _is_instance_ui(pid, ui_port)]
    if not owners:
        detail = f"pid {', '.join(str(pid) for pid in listeners)}" if listeners else "an unidentified process"
        print(f"[run_demo] port {ui_port} is held by {detail}, which this launcher does not own; left running")
        return 1
    stopped = _stop_pids(owners)
    print(f"[run_demo] stopped {stopped} Web UI process(es) on port {ui_port}")
    return 0


def _validate_run_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Reject option combinations the launcher cannot honour."""
    if args.discovery == DISCOVERY_EMS and args.transport != "webhook":
        parser.error(
            "EMS discovery uses message:send + push notifications; --transport must be webhook"
        )


def main() -> int:
    """Resolve the configuration, start the Web UI child and wait for it."""
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(line_buffering=True)
        except ValueError:
            pass

    # ``--env-file`` selects the configuration explicitly; otherwise the first sample .env wins.
    # The raw argv is inspected first because the parser defaults themselves come from that file.
    default_env_file = os.environ.get("A2AT_SAMPLE_ENV_FILE", "").strip()
    explicit_env = _env_file_argument(sys.argv[1:]) or default_env_file
    source_env, env_error = _resolve_source_env(explicit_env)
    if env_error is not None:
        print(f"[run_demo] {env_error}")
        return 2
    source_values = _read_env(source_env) if source_env is not None else {}
    _export_observability_env(source_values)
    parser = _build_parser(
        default_ui_port=_ui_port_default(source_values),
        default_ui_host=_ui_host_default(source_values),
        values=source_values,
        env_file_default=default_env_file,
    )
    args = parser.parse_args()
    if args.protocol:
        # ``a2a`` is the user-facing name of the standard-A2A form; the rest of the launcher keeps
        # the historical internal value.
        args.protocol = normalize_protocol_name(args.protocol)
    else:
        # The launcher always serves the UI, which advertises both request forms.
        args.protocol = PROTOCOL_MODE_BOTH
    if args.ems:
        # Compatibility flag: it still forces the vendor deployment.
        args.discovery = DISCOVERY_EMS
    if args.env_file:
        source_env, env_error = _resolve_source_env(args.env_file)
        if env_error is not None:
            print(f"[run_demo] {env_error}")
            return 2
    if args.transport is None:
        # The vendor EMS pushes status updates, so webhook is the deployment default; SSE stays
        # available through A2AT_SAMPLE_TRANSPORT=sse for a direct external server.
        args.transport = "webhook"
    if args.pure_message_mode:
        # A CLI choice beats a sourced .env in every child: the launcher environment is inherited
        # and ``infra.config`` reads it before the per-run file.
        os.environ[PURE_MESSAGE_MODE_ENV_KEY] = args.pure_message_mode
    if args.pure_hop:
        # Deployment-level standard-A2A hop; validated by load_config against the discovery mode.
        os.environ[PURE_HOP_ENV_KEY] = args.pure_hop

    from infra.logging_setup import configure_logging

    configure_logging()

    stop_code = _stop_requested(args, parser)
    if stop_code is not None:
        return stop_code
    _validate_run_args(args, parser)

    python = sys.executable
    if not _preflight(python, source_env):
        return 1

    os.environ["A2AT_LANGUAGE"] = args.language
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    webhook_port = _env_int(source_values, "A2AT_SAMPLE_WEBHOOK_PORT", DEFAULT_WEBHOOK_PORT)
    # A registered callback must name the port this process actually binds. Process env, the
    # source .env and a launch script's exports can disagree, and the EMS would push to the wrong
    # place while the receiver still looks healthy, so fail before warming the model.
    allow_callback_port_mismatch = _env_truthy(
        source_values, "A2AT_SAMPLE_ALLOW_CALLBACK_PORT_MISMATCH"
    )
    if allow_callback_port_mismatch:
        # The receiver warns from its own process env; keep the child view consistent with the
        # launcher's accept decision even when the flag came from the source .env.
        os.environ["A2AT_SAMPLE_ALLOW_CALLBACK_PORT_MISMATCH"] = "1"
    base_public_url = _env_str(source_values, "A2AT_SAMPLE_WEBHOOK_PUBLIC_URL", "")
    if args.transport == "webhook":
        error = _callback_url_port_error(
            "A2AT_SAMPLE_WEBHOOK_PUBLIC_URL",
            base_public_url,
            webhook_port,
            allow_mismatch=allow_callback_port_mismatch,
        )
        if error is not None:
            print(error)
            return 2
        if webhook_port == args.ui_port:
            print(
                "[run_demo] A2AT_SAMPLE_WEBHOOK_PORT must differ from --ui-port; "
                "the UI process binds both."
            )
            return 2
    env_path = _write_run_env(
        source=source_env,
        language=args.language,
        model_mode="live",
        discovery=args.discovery,
        transport=args.transport,
        webhook_port=webhook_port,
        webhook_host=args.webhook_host,
        protocol=args.protocol,
        intent_mode=args.intent_mode,
        pure_message_mode=args.pure_message_mode,
        pure_hop=args.pure_hop,
    )

    from infra.config import load_config

    try:
        resolved_config = load_config(env_path=env_path)
    except ValueError as exc:
        print(f"[run_demo] {exc}")
        return 1
    _apply_ca_bundle(resolved_config.ca_bundle)
    try:
        ui_sdk_env = _process_observability_env(resolved_config, "ui")
    except ValueError as exc:
        print(f"[run_demo] {exc}")
        return 1
    _warm_live_model(resolved_config)
    print(
        f"[run_demo] resolved: model_mode={resolved_config.model_mode}, "
        f"model={resolved_config.model_label}, language={resolved_config.language}, "
        f"provider={resolved_config.adk_model_provider}, discovery={resolved_config.discovery}, "
        f"transport={resolved_config.transport}, "
        f"pure_hop={resolved_config.pure_hop}, "
        f"pure_message_mode={resolved_config.pure_message_mode}, "
        f"intent_mode={resolved_config.intent_mode}, "
        f"ems_region={resolved_config.ems_region or '-'}"
    )

    if args.server_url:
        ui_server_url = args.server_url
    elif args.discovery == DISCOVERY_EMS:
        ui_server_url = resolved_config.ems_a2a_base
    else:
        # External direct discovery without an explicit URL uses the configured endpoint.
        ui_server_url = f"http://{resolved_config.host}:{resolved_config.port}"

    # A standard-A2A EMS hop addresses the vendor itself; the client reads that endpoint from
    # ``A2AT_SAMPLE_DIRECT_SERVER_URL`` when the hop is pinned.
    direct_server_url = args.server_url or (
        resolved_config.ems_a2a_base if resolved_config.pure_hop == PURE_HOP_EMS else ""
    )
    # ``infra.config`` prefers the process environment over the per-run .env, so a launch
    # shell that sourced the source .env (``set -a``) would otherwise override the hop the
    # launcher selected. Pin the deployment discovery and the direct endpoint so a stale
    # export cannot silently change the deployment.
    ui_topology_env = {
        "A2AT_SAMPLE_DISCOVERY": args.discovery,
        "A2AT_SAMPLE_PURE_HOP": resolved_config.pure_hop,
        **({"A2AT_SAMPLE_DIRECT_SERVER_URL": direct_server_url} if direct_server_url else {}),
        # CLI values must win over an exported shell value; infra.config prefers the
        # process environment over RUN_DIR/.env, so an un-pinned CLI flag silently loses.
        "A2AT_SAMPLE_MODEL_MODE": "live",
        **(
            {"A2AT_SAMPLE_INTENT_MODE": args.intent_mode}
            if args.intent_mode
            else {}
        ),
        **(
            {"A2AT_SAMPLE_WEBHOOK_HOST": args.webhook_host}
            if args.webhook_host
            else {}
        ),
        **ui_sdk_env,
    }
    ui_args = [
        "--env-file",
        str(env_path),
        "--host",
        args.ui_host,
        "--port",
        str(args.ui_port),
        "--mode",
        args.mode,
        "--transport",
        args.transport,
        "--brand",
        args.brand,
        "--server-url",
        ui_server_url,
        "--protocol",
        args.protocol,
    ]
    if args.discovery == DISCOVERY_EMS:
        # The UI derives each protocol's discovery/transport default: both request forms
        # address the vendor EMS.
        ui_args.append("--ems")
    if args.allow_insecure_bind:
        ui_args.append("--allow-insecure-bind")

    probe_host = _probe_host(args.ui_host)
    if _port_open(args.ui_port, probe_host):
        print(
            f"[run_demo] UI port {args.ui_port} is already in use; run --stop to reclaim "
            f"this instance's Web UI, free the port, or choose another one."
        )
        return 1

    print(
        f"[run_demo] starting Web UI (scenario selectable, mode confirm/auto/manual, "
        f"transport={args.transport}, language={args.language}, model_mode=live) ..."
    )
    log_path = RUN_DIR / "ui.log"
    log_handle = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [python, "-m", UI_MODULE, *ui_args],
        cwd=str(RUN_DIR),
        env=_child_env(args.language, ui_topology_env),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    pump = threading.Thread(target=_pump_pipe, args=(proc.stdout, log_handle), daemon=True)
    pump.start()
    try:
        if not _wait_port(args.ui_port, args.timeout, proc, probe_host):
            print("[run_demo] Web UI failed to start")
            pump.join(timeout=1.0)
            _show_tail(log_path)
            _stop_pids([proc.pid])
            return 1
        return_code = _wait_ui(proc)
        if return_code != 0:
            print(f"[run_demo] Web UI exited with code {proc.returncode}")
        return return_code
    except KeyboardInterrupt:
        print("\n[run_demo] interrupted")
        return 130
    finally:
        stopped = _stop_pids([proc.pid])
        pump.join(timeout=2.0)
        log_handle.close()
        if args.keep_logs:
            print(f"\n[run_demo] stopped {stopped} Web UI process(es); logs kept at {RUN_DIR}")
        else:
            print(f"\n[run_demo] stopped {stopped} Web UI process(es)")
            shutil.rmtree(RUN_DIR, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
