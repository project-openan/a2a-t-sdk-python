"""Tests for the launcher defaults and PID reuse decisions of ``run_demo.py``."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import run_demo as run_demo
from dotenv import dotenv_values
from data_model.run_constants import (
    PROTOCOL_A2A_T,
    PROTOCOL_MODE_BOTH,
    PROTOCOL_PURE,
    normalize_protocol_name,
)


def test_write_run_env_points_the_ui_at_the_client_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The Web UI reads one absolute SQLite client store."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    env_path = run_demo._write_run_env(
        source=None,
        language="en-US",
        model_mode="live",
        discovery="direct",
        transport="sse",
        webhook_port=0,
    )

    values = dotenv_values(env_path)
    client_db = Path(str(values["A2AT_SAMPLE_CLIENT_DB"]))

    assert client_db.is_absolute()
    assert client_db == run_demo.CLIENT_DB_PATH
    assert client_db.name == "client-state.sqlite3"
    assert Path(str(values["A2AT_SAMPLE_RUNS_DIR"])) == run_demo.RUNS_DIR


def test_write_run_env_carries_the_pure_message_mode_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The launcher's override must reach every file reader, not only its own process."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    monkeypatch.delenv("A2AT_SAMPLE_PURE_MESSAGE_MODE", raising=False)
    env_path = run_demo._write_run_env(
        source=None,
        language="en-US",
        model_mode="live",
        discovery="ems",
        transport="webhook",
        webhook_port=9001,
        protocol="both",
        pure_message_mode="stream",
    )

    assert dotenv_values(env_path)["A2AT_SAMPLE_PURE_MESSAGE_MODE"] == "stream"


def test_write_run_env_keeps_ems_discovery_for_pure_ems(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """pure + EMS must keep ems discovery without inventing a local direct endpoint."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    env_path = run_demo._write_run_env(
        source=None,
        language="en-US",
        model_mode="live",
        discovery="ems",
        transport="webhook",
        webhook_port=9001,
        protocol="pure",
    )

    values = dotenv_values(env_path)
    assert values["A2AT_SAMPLE_DISCOVERY"] == "ems"
    assert values["A2AT_SAMPLE_TRANSPORT"] == "webhook"
    assert "A2AT_SAMPLE_DIRECT_SERVER_URL" not in values


def test_run_state_and_data_directories_are_configurable(tmp_path: Path) -> None:
    """Two launchers can use isolated pids/logs and isolated runs/sqlite directories."""
    env = dict(os.environ)
    env["A2AT_SAMPLE_RUN_DIR"] = str(tmp_path / "state")
    env["A2AT_SAMPLE_RUNS_DIR"] = str(tmp_path / "data")
    sample_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (sample_root, env.get("PYTHONPATH")) if part
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import run_demo as m; print(m.RUN_DIR); print(m.RUNS_DIR); print(m.CLIENT_DB_PATH)",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = result.stdout.strip().splitlines()

    assert Path(lines[0]) == tmp_path / "state"
    assert Path(lines[1]) == tmp_path / "data"
    assert Path(lines[2]) == tmp_path / "data" / "client-state.sqlite3"


def test_ui_port_default_reads_the_env_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """``A2AT_SAMPLE_UI_PORT`` is the default of ``--ui-port``; absent means 8080."""
    monkeypatch.delenv("A2AT_SAMPLE_UI_PORT", raising=False)
    assert run_demo._ui_port_default({}) == run_demo.DEFAULT_UI_PORT
    assert run_demo._ui_port_default({"A2AT_SAMPLE_UI_PORT": "18080"}) == 18080


def test_ui_host_default_reads_the_env_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """``A2AT_SAMPLE_UI_HOST`` is the default of ``--ui-host``; absent means loopback."""
    monkeypatch.delenv("A2AT_SAMPLE_UI_HOST", raising=False)
    assert run_demo._ui_host_default({}) == run_demo.DEFAULT_UI_HOST
    assert run_demo._ui_host_default({"A2AT_SAMPLE_UI_HOST": "0.0.0.0"}) == "0.0.0.0"


def test_the_user_facing_a2a_name_maps_to_the_standard_form() -> None:
    """``a2a`` is accepted by the CLI while the internal value stays stable."""
    assert normalize_protocol_name("a2a") == PROTOCOL_PURE
    assert normalize_protocol_name("a2a-t") == PROTOCOL_A2A_T
    assert normalize_protocol_name("both") == PROTOCOL_MODE_BOTH


def test_the_web_ui_serves_both_protocols_by_default() -> None:
    """A UI process advertises the in-page protocol switch unless one form is requested."""
    from console import serve

    args = serve._build_parser().parse_args(
        [
            "--env-file",
            ".env",
            "--port",
            "8080",
            "--scenario",
            "night",
            "--mode",
            "auto",
            "--transport",
            "sse",
        ]
    )
    assert args.protocol == PROTOCOL_MODE_BOTH


def test_parser_serves_the_web_ui_by_default() -> None:
    """The launcher is UI-only; --ui is kept as a compatibility flag for launch scripts."""
    assert run_demo._build_parser().parse_args([]).ui is True


def test_parser_transport_reads_the_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every deployment key has the same precedence: CLI > shell > .env."""
    monkeypatch.delenv("A2AT_SAMPLE_TRANSPORT", raising=False)
    parser = run_demo._build_parser(values={"A2AT_SAMPLE_TRANSPORT": "sse"})

    assert parser.parse_args([]).transport == "sse"


def test_parser_defaults_to_ems_discovery() -> None:
    """The sample is an EMS client; direct discovery is the explicit external-server path."""
    assert run_demo._build_parser().parse_args([]).discovery == "ems"


def test_parser_defaults_the_presentation_to_confirm_mode() -> None:
    """The engineer confirms the recommendation; the scripted tester keeps its fixed auto mode."""
    assert run_demo._build_parser().parse_args([]).mode == "confirm"


def test_parser_uses_the_configured_ui_port_default() -> None:
    """An explicit ``--ui-port`` overrides the configured default."""
    parser = run_demo._build_parser(default_ui_port=18080)

    assert parser.parse_args([]).ui_port == 18080
    assert parser.parse_args(["--ui-port", "9999"]).ui_port == 9999


def test_parser_uses_the_configured_ui_host_default() -> None:
    """An explicit ``--ui-host`` overrides the configured default."""
    parser = run_demo._build_parser(default_ui_host="0.0.0.0")

    assert parser.parse_args([]).ui_host == "0.0.0.0"
    assert parser.parse_args(["--ui-host", "127.0.0.1"]).ui_host == "127.0.0.1"


def test_stop_pids_does_not_count_already_exited_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported ``stopped N`` counts real terminations, not kill attempts."""
    monkeypatch.setattr(run_demo, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(
        run_demo.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("a dead PID must not be killed again"),
    )

    assert run_demo._stop_pids([11, 12, 12]) == 0


def test_probe_host_maps_wildcard_binds_to_loopback() -> None:
    """A UI bound to ``0.0.0.0`` is probed through loopback; a specific host is used directly."""
    assert run_demo._probe_host("0.0.0.0") == "127.0.0.1"
    assert run_demo._probe_host("") == "127.0.0.1"
    assert run_demo._probe_host("192.168.1.20") == "192.168.1.20"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # managed child of THIS instance: the per-run env file names our state directory
        ("python -m console.serve --env-file {run_env} --port 8080", True),
        # same sample, but the state directory belongs to a second instance
        ("python -m console.serve --env-file C:/elsewhere/adk/.env --port 8080", False),
        # managed child without the instance marker cannot be proven ours
        ("python -m console.serve --port 8080", False),
        # a launcher that is not serving the UI is never the ownership proof
        ("python run_demo.py --ui", False),
        ("python -m run_demo --scenario night", False),
        ("nginx -g daemon off;", False),
        ("", False),
    ],
)
def test_instance_ui_requires_proof_of_ownership(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, expected: bool
) -> None:
    """Matching the sample is not enough: another instance runs the same command line."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    run_env = str(tmp_path / ".env")
    monkeypatch.setattr(
        run_demo, "_process_command_line", lambda pid: command.replace("{run_env}", run_env)
    )

    assert run_demo._is_instance_ui(1234, 8080) is expected


def test_web_serve_parser_accepts_the_launcher_arguments(tmp_path: Path) -> None:
    """The UI child entrypoint understands everything the launcher passes."""
    from console import serve

    args = serve._build_parser().parse_args(
        [
            "--env-file",
            str(tmp_path / ".env"),
            "--host",
            "0.0.0.0",
            "--port",
            "8080",
            "--scenario",
            "night",
            "--mode",
            "auto",
            "--transport",
            "sse",
            "--server-url",
            "http://127.0.0.1:8000",
        ]
    )

    assert args.env_file == tmp_path / ".env"
    assert args.port == 8080


def test_write_run_env_anchors_relative_webhook_tls_paths_to_the_sample_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The client runs from RUN_DIR, so relative certificate paths must be made absolute."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    source = tmp_path / "source.env"
    source.write_text(
        "A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://141.5.146.234:9000/webhook\n"
        "A2AT_SAMPLE_WEBHOOK_TLS_CERT=Orange/server.cer\n"
        "A2AT_SAMPLE_WEBHOOK_TLS_KEY=Orange/server_key_nopass.pem\n"
        "A2AT_SAMPLE_WEBHOOK_AUTH_CREDENTIALS=north:secret\n",
        encoding="utf-8",
    )

    env_path = run_demo._write_run_env(
        source=source,
        language="en-US",
        model_mode="live",
        discovery="ems",
        transport="webhook",
        webhook_port=9000,
    )

    values = dotenv_values(env_path)
    assert Path(str(values["A2AT_SAMPLE_WEBHOOK_TLS_CERT"])) == run_demo.CASE_DIR / "Orange" / "server.cer"
    assert Path(str(values["A2AT_SAMPLE_WEBHOOK_TLS_KEY"])) == run_demo.CASE_DIR / "Orange" / "server_key_nopass.pem"
    assert values["A2AT_SAMPLE_WEBHOOK_PUBLIC_URL"] == "https://141.5.146.234:9000/webhook"
    assert values["A2AT_SAMPLE_WEBHOOK_AUTH_CREDENTIALS"] == "north:secret"


def test_write_run_env_anchors_a_relative_ca_bundle_to_the_sample_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The child processes run from RUN_DIR, so the bundle path must be absolute there too."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    source = tmp_path / "source.env"
    source.write_text(
        "A2AT_SAMPLE_CA_BUNDLE=certs/private-ca-bundle.pem\n",
        encoding="utf-8",
    )

    env_path = run_demo._write_run_env(
        source=source,
        language="en-US",
        model_mode="live",
        discovery="direct",
        transport="sse",
        webhook_port=0,
    )

    values = dotenv_values(env_path)
    assert Path(str(values["A2AT_SAMPLE_CA_BUNDLE"])) == (
        run_demo.CASE_DIR / "certs" / "private-ca-bundle.pem"
    )


def test_apply_ca_bundle_exports_every_stack_and_reports_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One sample key must make requests, httpx, OTel and the tester read-back trust the CA."""
    derived = (
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_FILE",
        "OTEL_EXPORTER_OTLP_CERTIFICATE",
        "LANGFUSE_CACERT",
    )
    for key in derived:
        # delenv records nothing for an absent key; set first so the raw export is undone.
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)

    applied = run_demo._apply_ca_bundle("C:/certs/ca.pem")

    assert set(applied) == set(derived)
    for key in derived:
        assert os.environ[key] == "C:/certs/ca.pem"
    assert "C:/certs/ca.pem" in capsys.readouterr().out


def test_apply_ca_bundle_is_a_noop_without_a_bundle(capsys: pytest.CaptureFixture[str]) -> None:
    """A deployment without a private CA keeps the standard trust store."""
    assert run_demo._apply_ca_bundle("") == ()
    assert capsys.readouterr().out == ""


def test_write_run_env_carries_the_langfuse_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The client exports to Langfuse from the per-run .env, so the source keys must survive."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    source = tmp_path / "source.env"
    source.write_text(
        "LANGFUSE_PUBLIC_KEY=pk-lf-test\nLANGFUSE_SECRET_KEY=sk-lf-test\nLANGFUSE_BASE_URL=http://localhost:18080\n",
        encoding="utf-8",
    )

    env_path = run_demo._write_run_env(
        source=source,
        language="en-US",
        model_mode="live",
        discovery="ems",
        transport="webhook",
        webhook_port=9000,
    )

    values = dotenv_values(env_path)
    assert values["LANGFUSE_PUBLIC_KEY"] == "pk-lf-test"
    assert values["LANGFUSE_SECRET_KEY"] == "sk-lf-test"
    assert values["LANGFUSE_BASE_URL"] == "http://localhost:18080"


def test_write_run_env_lets_the_shell_override_the_webhook_callback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A second instance registers its own callback instead of the shared one in the source .env."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    monkeypatch.setenv("A2AT_SAMPLE_WEBHOOK_PUBLIC_URL", "https://example.test:9001/webhook")
    source = tmp_path / "source.env"
    source.write_text(
        "A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://example.test:9000/webhook\n",
        encoding="utf-8",
    )

    env_path = run_demo._write_run_env(
        source=source,
        language="en-US",
        model_mode="live",
        discovery="ems",
        transport="webhook",
        webhook_port=9000,
    )

    assert dotenv_values(env_path)["A2AT_SAMPLE_WEBHOOK_PUBLIC_URL"] == ("https://example.test:9001/webhook")


def test_write_run_env_lets_the_shell_override_the_model_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A launcher script exporting the lab model must not be shadowed by the source .env."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    monkeypatch.setenv("ADK_MODEL_NAME", "openai/qwen3-32b")
    monkeypatch.setenv("ADK_MODEL_API_BASE", "http://71.77.65.40:8008/v1")
    monkeypatch.setenv("ADK_MODEL_API_KEY", "lab-key")
    monkeypatch.setenv("A2AT_LLM_MODEL", "qwen3-32b")
    monkeypatch.setenv("A2AT_LLM_BASE_URL", "http://71.77.65.40:8008/v1")
    source = tmp_path / "source.env"
    source.write_text(
        "ADK_MODEL_NAME=openai/deepseek-from-file\n"
        "ADK_MODEL_API_BASE=http://127.0.0.1:31943/v1\n"
        "A2AT_LLM_MODEL=deepseek-from-file\n"
        "A2AT_LLM_BASE_URL=http://127.0.0.1:31943/v1\n",
        encoding="utf-8",
    )

    env_path = run_demo._write_run_env(
        source=source,
        language="en-US",
        model_mode="live",
        discovery="ems",
        transport="webhook",
        webhook_port=9000,
    )

    values = dotenv_values(env_path)
    assert values["ADK_MODEL_NAME"] == "openai/qwen3-32b"
    assert values["ADK_MODEL_API_BASE"] == "http://71.77.65.40:8008/v1"
    assert values["ADK_MODEL_API_KEY"] == "lab-key"
    assert values["A2AT_LLM_MODEL"] == "qwen3-32b"
    assert values["A2AT_LLM_BASE_URL"] == "http://71.77.65.40:8008/v1"


def test_env_file_argument_selects_one_configuration(tmp_path: Path) -> None:
    """Launch scripts select their profile explicitly instead of relying on the launcher's guess."""
    path = tmp_path / "yellow.env"
    path.write_text("A2AT_LANGUAGE=en-US\n", encoding="utf-8")

    assert run_demo._env_file_argument(["--env-file", str(path)]) == str(path)
    assert run_demo._env_file_argument([f"--env-file={path}"]) == str(path)

    selected, error = run_demo._resolve_source_env(str(path))
    assert selected == path
    assert error is None


def test_a_missing_env_file_is_reported(tmp_path: Path) -> None:
    selected, error = run_demo._resolve_source_env(str(tmp_path / "missing.env"))

    assert selected is None
    assert error is not None
    assert "not found" in error


def test_the_parser_exposes_the_env_file_option() -> None:
    args = run_demo._build_parser().parse_args(["--env-file", "profile.env"])

    assert args.env_file == "profile.env"


def test_observability_keys_from_the_selected_file_reach_child_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK exporter reads os.getenv, so a key only in --env-file must be exported."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "from-shell")

    run_demo._export_observability_env(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://langfuse.local/api/public/otel",
            "OTEL_SERVICE_NAME": "from-file",
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
            "A2AT_SAMPLE_RUNS_DIR": "runs",
        }
    )

    import os

    assert os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://langfuse.local/api/public/otel"
    # A shell export wins over the file value.
    assert os.environ["OTEL_SERVICE_NAME"] == "from-shell"
    assert os.environ["LANGFUSE_PUBLIC_KEY"] == "pk-lf-test"
    # Non-observability sample settings stay in the per-run .env, not the launcher environment.
    assert "A2AT_SAMPLE_RUNS_DIR" not in os.environ


def test_read_env_applies_dotenv_quoting_and_export_prefix(tmp_path: Path) -> None:
    """The launcher must parse a .env exactly like python-dotenv does.

    A quoted value used to keep its quotes, so the launcher exported ``"sk-..."`` (44 characters)
    to every child and the OTLP Basic credential carried those two extra characters.
    """
    source = tmp_path / "source.env"
    source.write_text(
        'LANGFUSE_PUBLIC_KEY="pk-lf-b822aaa6-e1b6-4e98-a16c-4c7537f9f30d"\n'
        "LANGFUSE_SECRET_KEY='sk-lf-94386c80-138f-4ead-b2fd-5ef7a5e74540'\n"
        "export A2AT_SAMPLE_RUNS_DIR=runs\n",
        encoding="utf-8",
    )

    values = run_demo._read_env(source)

    assert values["LANGFUSE_PUBLIC_KEY"] == "pk-lf-b822aaa6-e1b6-4e98-a16c-4c7537f9f30d"
    assert values["LANGFUSE_SECRET_KEY"] == "sk-lf-94386c80-138f-4ead-b2fd-5ef7a5e74540"
    assert len(values["LANGFUSE_SECRET_KEY"]) == 42
    assert values["A2AT_SAMPLE_RUNS_DIR"] == "runs"
    assert values == {key: value for key, value in dotenv_values(source).items() if value is not None}


def test_quoted_langfuse_keys_reach_the_child_config_unquoted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The launcher exports the selected file's OTel keys, so quoting must be gone before that.

    The children read ``os.environ`` before their ``.env``; a quoted export therefore decides the
    Langfuse credential for the whole process tree.
    """
    from infra.config import load_config

    for key in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    source = tmp_path / "source.env"
    source.write_text(
        "A2AT_LANGUAGE=en-US\n"
        'LANGFUSE_PUBLIC_KEY="pk-lf-b822aaa6-e1b6-4e98-a16c-4c7537f9f30d"\n'
        'LANGFUSE_SECRET_KEY="sk-lf-94386c80-138f-4ead-b2fd-5ef7a5e74540"\n',
        encoding="utf-8",
    )
    run_demo._export_observability_env(run_demo._read_env(source))

    config = load_config(env_path=source)

    assert config.langfuse_public_key == "pk-lf-b822aaa6-e1b6-4e98-a16c-4c7537f9f30d"
    assert config.langfuse_secret_key == "sk-lf-94386c80-138f-4ead-b2fd-5ef7a5e74540"


def test_load_config_drops_quotes_exported_around_a_langfuse_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Windows shell export keeps its quotes; a Langfuse key never contains them."""
    from infra.config import load_config

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", '"pk-lf-test"')
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "'sk-lf-test'")
    source = tmp_path / "source.env"
    source.write_text("A2AT_LANGUAGE=en-US\n", encoding="utf-8")

    config = load_config(env_path=source)

    assert config.langfuse_public_key == "pk-lf-test"
    assert config.langfuse_secret_key == "sk-lf-test"


class _FakeChild:
    """Minimal ``Popen`` stand-in that records the env of every started child."""

    started: list[dict[str, object]] = []

    def __init__(self, command: list[str], **kwargs: Any) -> None:
        self.command = command
        self.pid = 5000 + len(_FakeChild.started)
        self.returncode = 0
        self.stdout = io.StringIO("")
        _FakeChild.started.append({"command": command, "env": dict(kwargs.get("env") or {})})

    def poll(self) -> int:
        return 0


def _resolved_config() -> SimpleNamespace:
    """Return the config fields printed and used by the launcher after ``load_config``."""
    return SimpleNamespace(
        model_mode="live",
        model_label="test-model",
        language="zh-CN",
        adk_model_provider="litellm",
        discovery="ems",
        transport="webhook",
        pure_hop="ems",
        pure_message_mode="send",
        intent_mode="processed",
        ems_region="A2ATestRegion",
        ems_a2a_base="https://ems.example/a2a/json",
        ca_bundle="",
    )


def _launch_both_ems(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source_lines: list[str],
    configure: Callable[[pytest.MonkeyPatch], None] | None = None,
    extra_args: list[str] | None = None,
) -> tuple[int, list[dict[str, object]], list[int]]:
    """Run ``main`` for ``--protocol both --ems`` with every child process stubbed out."""
    env_file = tmp_path / "source.env"
    env_file.write_text("\n".join(source_lines), encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    warmups: list[int] = []
    _FakeChild.started = []

    monkeypatch.setattr(run_demo, "RUN_DIR", run_dir)
    monkeypatch.setattr(sys, "argv", [
        "run_demo.py",
        "--env-file",
        str(env_file),
        "--protocol",
        "both",
        "--ems",
        "--transport",
        "webhook",
        "--ui",
        "--ui-port",
        "18080",
        *(extra_args or []),
    ])
    monkeypatch.setattr(run_demo, "_preflight", lambda *_: True)
    monkeypatch.setattr(run_demo, "_warm_live_model", lambda _config: warmups.append(1))
    monkeypatch.setattr(run_demo, "_port_open", lambda *a, **k: False)
    monkeypatch.setattr(run_demo, "_wait_port", lambda *a, **k: True)
    monkeypatch.setattr(run_demo, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(run_demo, "_stop_pids", lambda pids: len(pids))
    monkeypatch.setattr(run_demo.subprocess, "Popen", _FakeChild)
    monkeypatch.setattr("infra.config.load_config", lambda **_: _resolved_config())
    if configure is not None:
        configure(monkeypatch)

    code = run_demo.main()
    return code, _FakeChild.started, warmups


def _both_ems_source(*extra: str, oss_port: int = 9001) -> list[str]:
    del oss_port
    return [
        "A2AT_SAMPLE_WEBHOOK_PORT=9000",
        "A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://ems.example:9000/webhook",
        *extra,
    ]


def test_pure_hop_ems_points_the_ui_at_the_ems(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A direct standard-A2A hop calls the vendor itself; no forwarding process is needed."""

    def configure(mp: pytest.MonkeyPatch) -> None:
        direct = _resolved_config()
        direct.pure_hop = "ems"
        mp.setattr("infra.config.load_config", lambda **_: direct)

    code, started, _ = _launch_both_ems(
        monkeypatch,
        tmp_path,
        _both_ems_source(),
        configure=configure,
    )

    assert code == 0
    modules = [str(call["command"][2]) for call in started]
    assert "protocol.oss_agent" not in modules
    ui = started[modules.index("console.serve")]["env"]
    assert ui["A2AT_SAMPLE_DISCOVERY"] == "ems"
    assert ui["A2AT_SAMPLE_PURE_HOP"] == "ems"
    assert ui["A2AT_SAMPLE_DIRECT_SERVER_URL"] == "https://ems.example/a2a/json"
    assert "--discovery" not in started[modules.index("console.serve")]["command"]


def test_both_ems_defaults_to_the_direct_hop_without_the_oss_callback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The deployment default is the EMS hop: no forwarding process, no extra callback requirement."""

    def configure(mp: pytest.MonkeyPatch) -> None:
        direct = _resolved_config()
        direct.pure_hop = "ems"
        mp.setattr("infra.config.load_config", lambda **_: direct)

    source = [
        "A2AT_SAMPLE_WEBHOOK_PORT=9000",
        "A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://ems.example:9000/webhook",
    ]

    code, started, _ = _launch_both_ems(
        monkeypatch, tmp_path, source, configure=configure
    )

    assert code == 0
    modules = [str(call["command"][2]) for call in started]
    assert "protocol.oss_agent" not in modules
    ui = started[modules.index("console.serve")]["env"]
    assert ui["A2AT_SAMPLE_PURE_HOP"] == "ems"
    assert ui["A2AT_SAMPLE_DIRECT_SERVER_URL"] == "https://ems.example/a2a/json"


def test_both_ems_passes_the_pure_message_mode_override_to_the_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A deployment can pin the standard-A2A method; the UI child inherits the choice."""
    monkeypatch.delenv("A2AT_SAMPLE_PURE_MESSAGE_MODE", raising=False)

    code, started, _ = _launch_both_ems(
        monkeypatch,
        tmp_path,
        _both_ems_source(),
        extra_args=["--pure-message-mode", "stream"],
    )

    assert code == 0
    modules = [str(call["command"][2]) for call in started]
    ui = started[modules.index("console.serve")]["env"]
    assert ui["A2AT_SAMPLE_PURE_MESSAGE_MODE"] == "stream"


def test_a_real_ems_run_still_requires_the_webhook_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["run_demo.py", "--ems", "--transport", "sse"])
    with pytest.raises(SystemExit) as error:
        run_demo.main()
    assert error.value.code == 2


def test_child_env_pins_the_launcher_run_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The web process must read the same launcher log directory the console indexes."""
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path / "state")
    monkeypatch.setenv("A2AT_SAMPLE_RUN_DIR", "/inherited/elsewhere")

    env = run_demo._child_env("en-US")

    assert env["A2AT_SAMPLE_RUN_DIR"] == str(tmp_path / "state")
    # ADK's LiteLLM guide requires UTF-8 mode on Windows; a launcher refactor must not drop it.
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"


def _sdk_trace_config(**overrides: Any) -> SimpleNamespace:
    """Build the subset of ``SampleConfig`` the SDK observability switch reads."""
    values: dict[str, Any] = {
        "trace_source": "local",
        "trace_backend": "langfuse",
        "sdk_otlp_endpoint": "",
        "sdk_otlp_protocol": "http/protobuf",
        "langfuse_base_url": "https://lf.example",
        "langfuse_public_key": "",
        "langfuse_secret_key": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_process_observability_env_is_empty_in_local_mode() -> None:
    config = _sdk_trace_config()

    assert run_demo._process_observability_env(config, "ui") == {}


def test_process_observability_env_uses_the_ui_service_name_in_both_mode() -> None:
    config = _sdk_trace_config(
        trace_source="both",
        langfuse_public_key="pk-lf-test",
        langfuse_secret_key="sk-lf-test",
    )

    ui = run_demo._process_observability_env(config, "ui")

    # Only the mode and the process name travel as env: endpoint, protocol, headers and the
    # signal switches ride the SDK config object built inside the process.
    assert ui == {
        "A2AT_SAMPLE_TRACE_SOURCE": "both",
        "OTEL_SERVICE_NAME": "ran-energy-saving-ui",
    }


def test_process_observability_env_rejects_an_unknown_process() -> None:
    with pytest.raises(ValueError, match="unknown process"):
        run_demo._process_observability_env(_sdk_trace_config(), "reporter")
    with pytest.raises(ValueError, match="unknown process"):
        run_demo._process_observability_env(_sdk_trace_config(), "server")


def test_write_run_env_carries_the_trace_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(run_demo, "RUN_DIR", tmp_path)
    monkeypatch.setenv("A2AT_SAMPLE_TRACE_SOURCE", "both")

    env_path = run_demo._write_run_env(
        source=None,
        language="en-US",
        model_mode="live",
        discovery="direct",
        transport="sse",
        webhook_port=0,
    )

    assert dotenv_values(env_path)["A2AT_SAMPLE_TRACE_SOURCE"] == "both"
