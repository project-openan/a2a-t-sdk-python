"""Tests for the unified sample configuration and model selection."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from dotenv import dotenv_values

from shared.config import (
    ADK_MODEL_API_BASE_ENV_KEY,
    ADK_MODEL_API_KEY_ENV_KEY,
    ADK_MODEL_NAME_ENV_KEY,
    ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS_ENV_KEY,
    ADK_MODEL_PROVIDER_ENV_KEY,
    ADK_OUTPUT_SCHEMA_WITH_TOOLS_FALSE,
    ADK_OUTPUT_SCHEMA_WITH_TOOLS_TRUE,
    ADK_SESSION_RETENTION_DAYS_ENV_KEY,
    AUTH_TOKEN_ENV_KEY,
    CA_BUNDLE_ENV_KEY,
    CLIENT_DB_ENV_KEY,
    CLIENT_MEMORY_TURNS_ENV_KEY,
    CLIENT_MIN_THROUGHPUT_ENV_KEY,
    DECISION_INSTRUCTION_MODE_DYNAMIC,
    DECISION_INSTRUCTION_MODE_ENV_KEY,
    DEFAULT_ADK_SESSION_RETENTION_DAYS,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_LLM_MAX_ATTEMPTS,
    DEFAULT_LLM_TIMEOUT_SECONDS,
    DEFAULT_MANUAL_DECISION_TIMEOUT_SECONDS,
    DEFAULT_PLANNER_MAX_STEPS,
    DEFAULT_WEBHOOK_IDLE_TIMEOUT,
    EMS_A2A_BASE_ENV_KEY,
    EMS_A2A_PORT_ENV_KEY,
    EMS_HOST_ENV_KEY,
    EMS_IDLE_TIMEOUT_ENV_KEY,
    EMS_INFER_NEGOTIATION_KIND_ENV_KEY,
    EMS_POLL_AFTER_ENV_KEY,
    EMS_READ_AFTER_SEND_ENV_KEY,
    EMS_REGION_ENV_KEY,
    EMS_REQUEST_TIMEOUT_ENV_KEY,
    EMS_SCHEME_ENV_KEY,
    EMS_SEND_TIMEOUT_ENV_KEY,
    EMS_STATE_POLL_ENV_KEY,
    EMS_TOKEN_PORT_ENV_KEY,
    EMS_TOKEN_URL_ENV_KEY,
    EMS_TOKEN_USER_ENV_KEY,
    EMS_TOKEN_VALUE_ENV_KEY,
    EMS_VERIFY_TLS_ENV_KEY,
    EMS_WIRE_LOG_ENV_KEY,
    HTTP_TIMEOUT_ENV_KEY,
    INTENT_MODE_ENV_KEY,
    LANGFUSE_BASE_URL_ENV_KEY,
    LANGFUSE_CAPTURE_CONTENT_ENV_KEY,
    LANGFUSE_ENABLED_ENV_KEY,
    LANGFUSE_ENVIRONMENT_ENV_KEY,
    LANGFUSE_FLUSH_AT_ENV_KEY,
    LANGFUSE_PUBLIC_KEY_ENV_KEY,
    LANGFUSE_SECRET_KEY_ENV_KEY,
    LANGFUSE_UI_BASE_URL_ENV_KEY,
    LLM_MAX_ATTEMPTS_ENV_KEY,
    LLM_TIMEOUT_ENV_KEY,
    LONG_TASK_TRACKING_ENV_KEY,
    MANUAL_DECISION_TIMEOUT_ENV_KEY,
    MODEL_MODE_LIVE,
    PLANNER_MAX_STEPS_ENV_KEY,
    PLANNER_MODEL_ENV_KEY,
    PLANNER_TIMEOUT_ENV_KEY,
    PROTOCOL_MODE_ENV_KEY,
    PURE_HOP_DIRECT,
    PURE_HOP_EMS,
    PURE_HOP_ENV_KEY,
    PURE_MESSAGE_MODE_ENV_KEY,
    RUNS_DIR_ENV_KEY,
    SERVER_AUTH_TOKEN_ENV_KEY,
    TASK_DB_ENV_KEY,
    TASK_POLL_INTERVAL_ENV_KEY,
    TRACE_DIR_ENV_KEY,
    TRACE_TOKEN_ENV_KEY,
    TRACE_URL_ENV_KEY,
    WEBHOOK_AUTH_CREDENTIALS_ENV_KEY,
    WEBHOOK_PUBLIC_URL_ENV_KEY,
    WEBHOOK_TLS_CERT_ENV_KEY,
    WEBHOOK_TLS_KEY_ENV_KEY,
    SampleConfig,
    load_config,
)
from shared.model_factory import build_adk_model, build_traced_adk_model

_ENV_KEYS = (
    ADK_MODEL_NAME_ENV_KEY,
    ADK_MODEL_API_BASE_ENV_KEY,
    ADK_MODEL_API_KEY_ENV_KEY,
    ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS_ENV_KEY,
    HTTP_TIMEOUT_ENV_KEY,
    LLM_TIMEOUT_ENV_KEY,
    LLM_MAX_ATTEMPTS_ENV_KEY,
    LONG_TASK_TRACKING_ENV_KEY,
    TASK_POLL_INTERVAL_ENV_KEY,
    EMS_POLL_AFTER_ENV_KEY,
    EMS_STATE_POLL_ENV_KEY,
    TASK_DB_ENV_KEY,
    CLIENT_DB_ENV_KEY,
    CLIENT_MEMORY_TURNS_ENV_KEY,
    ADK_SESSION_RETENTION_DAYS_ENV_KEY,
    SERVER_AUTH_TOKEN_ENV_KEY,
    PROTOCOL_MODE_ENV_KEY,
    TRACE_URL_ENV_KEY,
    TRACE_TOKEN_ENV_KEY,
    TRACE_DIR_ENV_KEY,
    WEBHOOK_PUBLIC_URL_ENV_KEY,
    WEBHOOK_TLS_CERT_ENV_KEY,
    WEBHOOK_TLS_KEY_ENV_KEY,
    WEBHOOK_AUTH_CREDENTIALS_ENV_KEY,
    PLANNER_MODEL_ENV_KEY,
    PLANNER_TIMEOUT_ENV_KEY,
    PLANNER_MAX_STEPS_ENV_KEY,
    EMS_HOST_ENV_KEY,
    EMS_SCHEME_ENV_KEY,
    EMS_A2A_PORT_ENV_KEY,
    EMS_TOKEN_PORT_ENV_KEY,
    EMS_A2A_BASE_ENV_KEY,
    EMS_TOKEN_URL_ENV_KEY,
    EMS_TOKEN_USER_ENV_KEY,
    EMS_TOKEN_VALUE_ENV_KEY,
    EMS_VERIFY_TLS_ENV_KEY,
    EMS_IDLE_TIMEOUT_ENV_KEY,
    EMS_REQUEST_TIMEOUT_ENV_KEY,
    EMS_REGION_ENV_KEY,
    EMS_WIRE_LOG_ENV_KEY,
    LANGFUSE_BASE_URL_ENV_KEY,
    LANGFUSE_CAPTURE_CONTENT_ENV_KEY,
    LANGFUSE_ENABLED_ENV_KEY,
    LANGFUSE_ENVIRONMENT_ENV_KEY,
    LANGFUSE_FLUSH_AT_ENV_KEY,
    LANGFUSE_PUBLIC_KEY_ENV_KEY,
    LANGFUSE_SECRET_KEY_ENV_KEY,
    LANGFUSE_UI_BASE_URL_ENV_KEY,
    RUNS_DIR_ENV_KEY,
    PURE_MESSAGE_MODE_ENV_KEY,
    CA_BUNDLE_ENV_KEY,
)


@pytest.fixture(autouse=True)
def _clear_timeout_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the process environment from leaking file-based values into the tests."""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_offline_config_loads_from_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_MODEL_MODE=live",
                "A2AT_LANGUAGE=en-US",
                "A2AT_SAMPLE_HOST=0.0.0.0",
                "A2AT_SAMPLE_PORT=8100",
                "A2AT_SAMPLE_WEBHOOK_PORT=0",
                "A2AT_SAMPLE_WEBHOOK_TOKEN=token-123",
                "A2AT_SAMPLE_WEBHOOK_IDLE_TIMEOUT=15",
                "ADK_MODEL_NAME=openai/test-model",
                "ADK_MODEL_API_BASE=http://127.0.0.1:1234/v1",
                "ADK_MODEL_API_KEY=secret",
                "A2AT_SAMPLE_DISCOVERY=direct",
                "A2AT_SAMPLE_TRANSPORT=webhook",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.model_mode == MODEL_MODE_LIVE
    assert config.model_label.startswith("live (")
    assert config.language == "en-US"
    assert config.host == "0.0.0.0"
    assert config.port == 8100
    assert config.webhook_port == 0
    assert config.webhook_token == "token-123"
    assert config.webhook_idle_timeout == 15
    assert config.discovery == "direct"
    assert config.transport == "webhook"


def test_example_env_keeps_the_web_ui_open_by_default() -> None:
    """A fresh copy of the template must not enable the Web UI bearer token."""
    source = Path(__file__).resolve().parents[2] / "env.example"

    values = dotenv_values(source)

    assert not values.get(AUTH_TOKEN_ENV_KEY)


def test_topology_and_trace_keys_load_from_the_env_file(tmp_path: Path) -> None:
    """A manual start must read the per-run ``.env``, not only the process environment.

    The launcher writes these keys into the per-run file. The server entry points used to read
    raw ``os.environ``, so a manually started process silently used the default protocol mode,
    callback host/port and no trace emitter.
    """
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_MODEL_MODE=live",
                f"{PROTOCOL_MODE_ENV_KEY}=both",
                f"{TRACE_URL_ENV_KEY}=http://127.0.0.1:8080",
                f"{TRACE_TOKEN_ENV_KEY}=trace-token",
                f"{TRACE_DIR_ENV_KEY}={tmp_path / 'traces'}",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.protocol_mode == "both"
    assert config.trace_url == "http://127.0.0.1:8080"
    assert config.trace_token == "trace-token"
    assert config.trace_dir == str(tmp_path / "traces")


def test_an_unsupported_protocol_mode_fails_loudly(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{PROTOCOL_MODE_ENV_KEY}=both-and-more\n", encoding="utf-8")

    with pytest.raises(ValueError, match=PROTOCOL_MODE_ENV_KEY):
        load_config(env_path=env_file)


def test_task_db_path_is_optional_and_must_be_absolute(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{TASK_DB_ENV_KEY}={tmp_path / 'tasks.sqlite3'}\n", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.task_db_path == str(tmp_path / "tasks.sqlite3")

    env_file.write_text(f"{TASK_DB_ENV_KEY}=relative/tasks.sqlite3\n", encoding="utf-8")
    with pytest.raises(ValueError, match=TASK_DB_ENV_KEY):
        load_config(env_path=env_file)

    env_file.write_text("A2AT_LANGUAGE=en-US\n", encoding="utf-8")
    assert load_config(env_path=env_file).task_db_path is None


def test_ca_bundle_resolves_a_relative_path_against_the_sample_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A launch script may name the bundle relative to the sample, like the webhook TLS pair."""
    monkeypatch.setattr("shared.config.SAMPLE_ROOT", tmp_path)
    pem = tmp_path / "huawei-proxy-cert" / "ca.pem"
    pem.parent.mkdir()
    pem.write_text("PEM", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(f"{CA_BUNDLE_ENV_KEY}=huawei-proxy-cert/ca.pem\n", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.ca_bundle == str(pem.resolve())


def test_ca_bundle_keeps_an_absolute_path_and_rejects_a_missing_file(tmp_path: Path) -> None:
    pem = tmp_path / "ca.pem"
    pem.write_text("PEM", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(f"{CA_BUNDLE_ENV_KEY}={pem}\n", encoding="utf-8")

    assert load_config(env_path=env_file).ca_bundle == str(pem)

    env_file.write_text(f"{CA_BUNDLE_ENV_KEY}={tmp_path / 'missing.pem'}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=CA_BUNDLE_ENV_KEY):
        load_config(env_path=env_file)

    env_file.write_text("A2AT_LANGUAGE=en-US\n", encoding="utf-8")
    assert load_config(env_path=env_file).ca_bundle == ""


def test_client_db_and_planner_settings(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                f"{CLIENT_DB_ENV_KEY}={tmp_path / 'client.sqlite3'}",
                f"{CLIENT_MEMORY_TURNS_ENV_KEY}=3",
                f"{CLIENT_MIN_THROUGHPUT_ENV_KEY}=2.5",
                f"{ADK_SESSION_RETENTION_DAYS_ENV_KEY}=30",
                f"{SERVER_AUTH_TOKEN_ENV_KEY}=server-secret",
                f"{PLANNER_MODEL_ENV_KEY}=planner-model",
                f"{PLANNER_TIMEOUT_ENV_KEY}=22",
                f"{PLANNER_MAX_STEPS_ENV_KEY}=7",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.client_db_path == str(tmp_path / "client.sqlite3")
    assert config.client_memory_turns == 3
    assert config.client_min_throughput_mbps == 2.5
    assert config.adk_session_retention_days == 30
    assert config.server_auth_token == "server-secret"
    assert config.planner_model == "planner-model"
    assert config.planner_timeout_seconds == 22.0
    assert config.planner_max_steps == 7


def test_planner_defaults_follow_the_adk_endpoint(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "ADK_MODEL_NAME=openai/mass/volcengine/deepseek-v4.1-flash",
                "ADK_MODEL_API_BASE=http://127.0.0.1:31943/v1",
                "ADK_MODEL_API_KEY=not-needed",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.planner_model == "mass/volcengine/deepseek-v4.1-flash"
    assert config.planner_api_base == "http://127.0.0.1:31943/v1"
    assert config.planner_api_key == "not-needed"
    assert config.planner_max_steps == DEFAULT_PLANNER_MAX_STEPS


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (CLIENT_DB_ENV_KEY, "relative/client.sqlite3"),
        (CLIENT_MEMORY_TURNS_ENV_KEY, "-1"),
        (CLIENT_MIN_THROUGHPUT_ENV_KEY, "0"),
        (ADK_SESSION_RETENTION_DAYS_ENV_KEY, "0"),
        (PLANNER_MAX_STEPS_ENV_KEY, "0"),
    ],
)
def test_client_and_planner_reject_invalid_values(tmp_path: Path, key: str, value: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{key}={value}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=key):
        load_config(env_path=env_file)


def test_missing_env_file_uses_offline_defaults(tmp_path: Path) -> None:
    config = load_config(env_path=tmp_path / "missing.env")

    assert config.model_mode == MODEL_MODE_LIVE
    assert config.http_timeout_seconds == DEFAULT_HTTP_TIMEOUT_SECONDS == 300.0
    assert config.llm_timeout_seconds == DEFAULT_LLM_TIMEOUT_SECONDS == 180.0
    assert config.llm_max_attempts == DEFAULT_LLM_MAX_ATTEMPTS == 1
    assert (
        config.manual_decision_timeout_seconds
        == DEFAULT_MANUAL_DECISION_TIMEOUT_SECONDS
        == 300.0
    )
    assert config.webhook_idle_timeout == DEFAULT_WEBHOOK_IDLE_TIMEOUT == 300
    assert DEFAULT_WEBHOOK_IDLE_TIMEOUT == int(DEFAULT_HTTP_TIMEOUT_SECONDS)
    assert config.adk_session_retention_days == DEFAULT_ADK_SESSION_RETENTION_DAYS == 7


def test_timeout_budgets_are_read_from_the_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                f"{HTTP_TIMEOUT_ENV_KEY}=240",
                f"{LLM_TIMEOUT_ENV_KEY}=12.5",
                f"{LLM_MAX_ATTEMPTS_ENV_KEY}=3",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.http_timeout_seconds == 240.0
    assert config.llm_timeout_seconds == 12.5
    assert config.llm_max_attempts == 3


@pytest.mark.parametrize("key", [HTTP_TIMEOUT_ENV_KEY, LLM_TIMEOUT_ENV_KEY])
@pytest.mark.parametrize("value", ["not-a-number", "0", "-1", "nan", "inf"])
def test_timeout_budgets_reject_non_positive_values(tmp_path: Path, key: str, value: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{key}={value}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=key):
        load_config(env_path=env_file)


def test_decision_budgets_are_read_from_the_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{MANUAL_DECISION_TIMEOUT_ENV_KEY}=45\n", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.manual_decision_timeout_seconds == 45.0


@pytest.mark.parametrize("key", [MANUAL_DECISION_TIMEOUT_ENV_KEY])
@pytest.mark.parametrize("value", ["not-a-number", "0", "-1", "nan", "inf"])
def test_decision_budgets_reject_non_positive_values(
    tmp_path: Path,
    key: str,
    value: str,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{key}={value}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=key):
        load_config(env_path=env_file)


@pytest.mark.parametrize("value", ["not-a-number", "0", "11", "-1"])
def test_llm_max_attempts_rejects_out_of_range_values(tmp_path: Path, value: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{LLM_MAX_ATTEMPTS_ENV_KEY}={value}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=LLM_MAX_ATTEMPTS_ENV_KEY):
        load_config(env_path=env_file)


def test_invalid_model_mode_is_rejected(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A2AT_SAMPLE_MODEL_MODE=network\n", encoding="utf-8")

    with pytest.raises(ValueError, match="A2AT_SAMPLE_MODEL_MODE"):
        load_config(env_path=env_file)


def test_build_adk_model_rejects_empty_live_model_name(offline_config: SampleConfig) -> None:
    from dataclasses import replace

    live_config = replace(offline_config, model_mode=MODEL_MODE_LIVE, adk_model_name="")

    with pytest.raises(ValueError, match="ADK_MODEL_NAME"):
        build_adk_model(live_config)


def test_build_adk_model_applies_the_live_timeout_and_disables_retries(
    offline_config: SampleConfig,
) -> None:
    from dataclasses import replace

    live_config = replace(
        offline_config,
        model_mode=MODEL_MODE_LIVE,
        llm_timeout_seconds=42.0,
    )

    model = build_adk_model(live_config)

    assert model.model == live_config.adk_model_name
    additional_args = getattr(model, "_additional_args")
    assert additional_args["timeout"] == 42.0
    assert additional_args["num_retries"] == 0


def test_build_adk_model_uses_the_bundled_litellm_cost_map(
    offline_config: SampleConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    monkeypatch.delenv("LITELLM_LOCAL_MODEL_COST_MAP", raising=False)
    live_config = replace(offline_config, model_mode=MODEL_MODE_LIVE)

    build_adk_model(live_config)

    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"


def test_build_adk_model_keeps_an_explicit_litellm_cost_map_choice(
    offline_config: SampleConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")
    live_config = replace(offline_config, model_mode=MODEL_MODE_LIVE)

    build_adk_model(live_config)

    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "false"


def test_adk_output_schema_with_tools_defaults_to_auto(tmp_path: Path) -> None:
    config = load_config(env_path=tmp_path / "missing.env")

    assert config.adk_model_output_schema_with_tools == "auto"


@pytest.mark.parametrize("value", ["auto", "true", "false", "FALSE"])
def test_adk_output_schema_with_tools_accepts_supported_values(tmp_path: Path, value: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS_ENV_KEY}={value}\n", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.adk_model_output_schema_with_tools == value.lower()


def test_adk_output_schema_with_tools_rejects_an_unknown_value(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS_ENV_KEY}=sometimes\n", encoding="utf-8")

    with pytest.raises(ValueError, match=ADK_MODEL_OUTPUT_SCHEMA_WITH_TOOLS_ENV_KEY):
        load_config(env_path=env_file)


def test_build_adk_model_can_disable_schema_with_tools(offline_config: SampleConfig) -> None:
    from dataclasses import replace

    live_config = replace(
        offline_config,
        model_mode=MODEL_MODE_LIVE,
        adk_model_output_schema_with_tools=ADK_OUTPUT_SCHEMA_WITH_TOOLS_FALSE,
    )

    model = build_adk_model(live_config)

    assert model.capabilities.output_schema_and_tools is False


def test_build_adk_model_can_force_schema_with_tools(offline_config: SampleConfig) -> None:
    from dataclasses import replace

    live_config = replace(
        offline_config,
        model_mode=MODEL_MODE_LIVE,
        adk_model_name="gemini-2.0-flash",
        adk_model_output_schema_with_tools=ADK_OUTPUT_SCHEMA_WITH_TOOLS_TRUE,
    )

    model = build_adk_model(live_config)

    assert model.capabilities.output_schema_and_tools is True


def test_the_traced_wrapper_keeps_the_overridden_capability(offline_config: SampleConfig) -> None:
    from dataclasses import replace

    live_config = replace(
        offline_config,
        model_mode=MODEL_MODE_LIVE,
        adk_model_output_schema_with_tools=ADK_OUTPUT_SCHEMA_WITH_TOOLS_FALSE,
    )

    model = build_traced_adk_model(live_config)

    assert model.capabilities.output_schema_and_tools is False


def test_ems_discovery_loads_the_vendor_connection_settings(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_A2A_BASE_ENV_KEY}=https://ems.example:31127/a2a/json/",
                f"{EMS_TOKEN_URL_ENV_KEY}=https://ems.example:27417/rest/plat/smapp/v1/sessions",
                f"{EMS_TOKEN_USER_ENV_KEY}=northbound",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=secret",
                f"{EMS_VERIFY_TLS_ENV_KEY}=true",
                f"{EMS_IDLE_TIMEOUT_ENV_KEY}=4.5",
                f"{EMS_REQUEST_TIMEOUT_ENV_KEY}=90",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.discovery == "ems"
    assert config.ems_a2a_base == "https://ems.example:31127/a2a/json"
    assert config.ems_token_url.endswith("/rest/plat/smapp/v1/sessions")
    assert config.ems_token_user == "northbound"
    assert config.ems_token_value == "secret"
    assert config.ems_verify_tls is True
    assert config.ems_idle_timeout == 4.5
    assert config.ems_request_timeout == 90.0


def test_the_ems_send_timeout_defaults_to_300_and_can_be_overridden(tmp_path: Path) -> None:
    """The vendor's Create has been observed at 200+ seconds; sends get a separate budget."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_A2A_BASE_ENV_KEY}=https://ems.example:31127/a2a/json",
                f"{EMS_TOKEN_URL_ENV_KEY}=https://ems.example:27417/rest/plat/smapp/v1/sessions",
                f"{EMS_TOKEN_USER_ENV_KEY}=northbound",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=secret",
            ]
        ),
        encoding="utf-8",
    )
    assert load_config(env_path=env_file).ems_send_timeout == 300.0

    env_file.write_text(
        env_file.read_text(encoding="utf-8") + f"\n{EMS_SEND_TIMEOUT_ENV_KEY}=450\n",
        encoding="utf-8",
    )
    assert load_config(env_path=env_file).ems_send_timeout == 450.0


def test_ems_host_alone_derives_both_standard_urls(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_HOST_ENV_KEY}=141.71.97.174",
                f"{EMS_TOKEN_USER_ENV_KEY}=northbound",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=secret",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.ems_a2a_base == "https://141.71.97.174:31127/a2a/json"
    assert config.ems_token_url == ("https://141.71.97.174:27417/rest/plat/smapp/v1/sessions")


def test_ems_scheme_and_ports_override_the_standard_surface(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_HOST_ENV_KEY}=127.0.0.1",
                f"{EMS_SCHEME_ENV_KEY}=http",
                f"{EMS_A2A_PORT_ENV_KEY}=18080",
                f"{EMS_TOKEN_PORT_ENV_KEY}=18080",
                f"{EMS_TOKEN_USER_ENV_KEY}=northbound",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=secret",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.ems_a2a_base == "http://127.0.0.1:18080/a2a/json"
    assert config.ems_token_url == "http://127.0.0.1:18080/rest/plat/smapp/v1/sessions"


def test_ems_explicit_urls_win_over_the_derived_ones(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_HOST_ENV_KEY}=ignored.example",
                f"{EMS_A2A_BASE_ENV_KEY}=https://gateway.example/custom/a2a",
                f"{EMS_TOKEN_URL_ENV_KEY}=https://gateway.example/custom/sessions",
                f"{EMS_TOKEN_USER_ENV_KEY}=northbound",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=secret",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.ems_a2a_base == "https://gateway.example/custom/a2a"
    assert config.ems_token_url == "https://gateway.example/custom/sessions"


def test_ems_discovery_rejects_an_incomplete_configuration(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A2AT_SAMPLE_DISCOVERY=ems\n", encoding="utf-8")

    with pytest.raises(ValueError, match="EMS discovery requires"):
        load_config(env_path=env_file)


def test_ems_region_and_wire_log_settings(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_HOST_ENV_KEY}=127.0.0.1",
                f"{EMS_TOKEN_USER_ENV_KEY}=user",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=value",
                f"{EMS_REGION_ENV_KEY}=A2ATestRegion",
                f"{EMS_WIRE_LOG_ENV_KEY}=0",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.ems_region == "A2ATestRegion"
    assert config.ems_wire_log is False


def test_ems_idle_defaults_to_two_minutes_and_read_after_send_is_on(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_HOST_ENV_KEY}=127.0.0.1",
                f"{EMS_TOKEN_USER_ENV_KEY}=user",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=value",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    # The vendor EMS can take well over a minute to send its first push; a short window turned
    # that wait into an early downgrade to polling and looked like the run had gone silent.
    assert config.ems_idle_timeout == 120.0
    assert config.ems_read_after_send is True


def test_ems_read_after_send_can_be_disabled(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                f"{EMS_READ_AFTER_SEND_ENV_KEY}=0",
                f"{EMS_IDLE_TIMEOUT_ENV_KEY}=60",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.ems_read_after_send is False
    assert config.ems_idle_timeout == 60.0


def test_ems_infers_a_missing_negotiation_template_uri_by_default(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_HOST_ENV_KEY}=127.0.0.1",
                f"{EMS_TOKEN_USER_ENV_KEY}=user",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=value",
            ]
        ),
        encoding="utf-8",
    )

    assert load_config(env_path=env_file).ems_infer_negotiation_kind is True


def test_ems_negotiation_kind_inference_can_be_disabled(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{EMS_INFER_NEGOTIATION_KIND_ENV_KEY}=0\n", encoding="utf-8")

    assert load_config(env_path=env_file).ems_infer_negotiation_kind is False


def test_ems_wire_log_defaults_to_on(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_HOST_ENV_KEY}=127.0.0.1",
                f"{EMS_TOKEN_USER_ENV_KEY}=user",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=value",
            ]
        ),
        encoding="utf-8",
    )

    assert load_config(env_path=env_file).ems_wire_log is True


def test_ems_tls_verification_defaults_to_off(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_A2A_BASE_ENV_KEY}=https://ems.example/a2a/json",
                f"{EMS_TOKEN_URL_ENV_KEY}=https://ems.example/sessions",
                f"{EMS_TOKEN_USER_ENV_KEY}=user",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=value",
            ]
        ),
        encoding="utf-8",
    )

    assert load_config(env_path=env_file).ems_verify_tls is False


def test_webhook_host_is_configurable_for_a_real_ems(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A2AT_SAMPLE_WEBHOOK_HOST=192.0.2.10\n", encoding="utf-8")

    assert load_config(env_path=env_file).webhook_host == "192.0.2.10"


def test_intent_mode_defaults_to_raw(tmp_path: Path) -> None:
    """A2A-T sends the operator text to the SDK; the display-only ADK intent is opt-in."""
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    assert load_config(env_path=env_file).intent_mode == "raw"


def test_intent_mode_can_be_processed(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{INTENT_MODE_ENV_KEY}=processed\n", encoding="utf-8")

    assert load_config(env_path=env_file).intent_mode == "processed"


def test_unsupported_intent_mode_is_rejected(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{INTENT_MODE_ENV_KEY}=guessed\n", encoding="utf-8")

    with pytest.raises(ValueError, match="INTENT_MODE"):
        load_config(env_path=env_file)


def test_decision_instruction_mode_defaults_to_dynamic(tmp_path: Path) -> None:
    """Per-run facts belong in the instruction unless a deployment opts out."""
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    assert (
        load_config(env_path=env_file).decision_instruction_mode
        == DECISION_INSTRUCTION_MODE_DYNAMIC
    )


@pytest.mark.parametrize("value", ["dynamic", "prompt", "PROMPT"])
def test_decision_instruction_mode_accepts_supported_values(tmp_path: Path, value: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{DECISION_INSTRUCTION_MODE_ENV_KEY}={value}\n", encoding="utf-8")

    assert load_config(env_path=env_file).decision_instruction_mode == value.lower()


def test_unsupported_decision_instruction_mode_is_rejected(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"{DECISION_INSTRUCTION_MODE_ENV_KEY}=sometimes\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="DECISION_INSTRUCTION_MODE"):
        load_config(env_path=env_file)


def test_langfuse_defaults_are_disabled_and_capture_content(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.langfuse_configured is False
    assert config.langfuse_enabled is None
    assert config.langfuse_base_url == "https://us.cloud.langfuse.com"
    assert config.langfuse_ui_base_url == "https://us.cloud.langfuse.com"
    assert config.langfuse_capture_content is True
    assert config.langfuse_environment == "demo"
    assert config.langfuse_flush_at == 4


def test_langfuse_flush_at_can_be_tuned(tmp_path: Path) -> None:
    """The batch size bounds the OTLP request body behind a size-limited egress proxy."""
    env_file = tmp_path / ".env"
    env_file.write_text(f"{LANGFUSE_FLUSH_AT_ENV_KEY}=1\n", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.langfuse_flush_at == 1


@pytest.mark.parametrize("value", ["0", "33", "abc"])
def test_langfuse_rejects_an_invalid_flush_at(tmp_path: Path, value: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{LANGFUSE_FLUSH_AT_ENV_KEY}={value}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=LANGFUSE_FLUSH_AT_ENV_KEY):
        load_config(env_path=env_file)


def test_langfuse_keys_enable_the_export(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                f"{LANGFUSE_PUBLIC_KEY_ENV_KEY}=pk-lf-test",
                f"{LANGFUSE_SECRET_KEY_ENV_KEY}=sk-lf-test",
                f"{LANGFUSE_BASE_URL_ENV_KEY}=https://langfuse.internal/",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.langfuse_configured is True
    assert config.langfuse_public_key == "pk-lf-test"
    assert config.langfuse_secret_key == "sk-lf-test"
    assert config.langfuse_base_url == "https://langfuse.internal"


def test_langfuse_can_be_forced_off_and_content_capture_disabled(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                f"{LANGFUSE_PUBLIC_KEY_ENV_KEY}=pk-lf-test",
                f"{LANGFUSE_SECRET_KEY_ENV_KEY}=sk-lf-test",
                f"{LANGFUSE_ENABLED_ENV_KEY}=0",
                f"{LANGFUSE_CAPTURE_CONTENT_ENV_KEY}=0",
                f"{LANGFUSE_ENVIRONMENT_ENV_KEY}=blue-zone",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.langfuse_enabled is False
    assert config.langfuse_configured is False
    assert config.langfuse_capture_content is False
    assert config.langfuse_environment == "blue-zone"


def test_langfuse_rejects_an_invalid_switch(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{LANGFUSE_ENABLED_ENV_KEY}=sometimes\n", encoding="utf-8")

    with pytest.raises(ValueError, match=LANGFUSE_ENABLED_ENV_KEY):
        load_config(env_path=env_file)


def test_runs_dir_defaults_to_the_sample_runs_directory(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert Path(config.runs_dir).name == "runs"
    assert Path(config.runs_dir).is_absolute()


def test_runs_dir_resolves_a_relative_value_against_the_sample_root(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{RUNS_DIR_ENV_KEY}=runs-pure\n", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert Path(config.runs_dir).name == "runs-pure"
    assert Path(config.runs_dir).is_absolute()


def test_runs_dir_accepts_an_absolute_value(tmp_path: Path) -> None:
    target = tmp_path / "custom-runs"
    env_file = tmp_path / ".env"
    env_file.write_text(f"{RUNS_DIR_ENV_KEY}={target}\n", encoding="utf-8")

    assert Path(load_config(env_path=env_file).runs_dir) == target




def test_pure_hop_defaults_to_the_direct_ran_hop(tmp_path: Path) -> None:
    """A local deployment sends standard A2A straight to the RAN Agent; no forwarding hop by default."""
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    assert load_config(env_path=env_file).pure_hop == PURE_HOP_DIRECT


def test_pure_hop_direct_requires_a_local_discovery(tmp_path: Path) -> None:
    """The direct local hop has no EMS endpoint to call, so the pairing is rejected."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{PURE_HOP_ENV_KEY}={PURE_HOP_DIRECT}",
                f"{EMS_A2A_BASE_ENV_KEY}=https://ems.example:31127/a2a/json",
                f"{EMS_TOKEN_URL_ENV_KEY}=https://ems.example:27417/rest/plat/smapp/v1/sessions",
                f"{EMS_TOKEN_USER_ENV_KEY}=northbound",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=secret",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=PURE_HOP_ENV_KEY):
        load_config(env_path=env_file)


def test_pure_hop_ems_requires_the_ems_discovery(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{PURE_HOP_ENV_KEY}={PURE_HOP_EMS}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=PURE_HOP_ENV_KEY):
        load_config(env_path=env_file)


def test_pure_hop_ems_loads_with_the_ems_discovery(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{PURE_HOP_ENV_KEY}={PURE_HOP_EMS}",
                f"{EMS_A2A_BASE_ENV_KEY}=https://ems.example:31127/a2a/json",
                f"{EMS_TOKEN_URL_ENV_KEY}=https://ems.example:27417/rest/plat/smapp/v1/sessions",
                f"{EMS_TOKEN_USER_ENV_KEY}=northbound",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=secret",
            ]
        ),
        encoding="utf-8",
    )

    assert load_config(env_path=env_file).pure_hop == PURE_HOP_EMS


def test_the_ems_discovery_defaults_to_the_direct_hop(tmp_path: Path) -> None:
    """A vendor-EMS deployment uses the direct hop unless it explicitly asks for the proxy."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_DISCOVERY=ems",
                f"{EMS_A2A_BASE_ENV_KEY}=https://ems.example:31127/a2a/json",
                f"{EMS_TOKEN_URL_ENV_KEY}=https://ems.example:27417/rest/plat/smapp/v1/sessions",
                f"{EMS_TOKEN_USER_ENV_KEY}=northbound",
                f"{EMS_TOKEN_VALUE_ENV_KEY}=secret",
            ]
        ),
        encoding="utf-8",
    )

    assert load_config(env_path=env_file).pure_hop == PURE_HOP_EMS


def test_pure_hop_rejects_an_unknown_value(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{PURE_HOP_ENV_KEY}=guessed\n", encoding="utf-8")

    with pytest.raises(ValueError, match=PURE_HOP_ENV_KEY):
        load_config(env_path=env_file)


def test_pure_message_mode_defaults_to_auto_regardless_of_transport(tmp_path: Path) -> None:
    """The peer AgentCard, not the deployment transport, picks the pure RPC method."""
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    assert load_config(env_path=env_file).pure_message_mode == "auto"

    env_file.write_text("A2AT_SAMPLE_TRANSPORT=webhook\n", encoding="utf-8")
    assert load_config(env_path=env_file).pure_message_mode == "auto"


def test_pure_message_mode_accepts_an_explicit_override(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"A2AT_SAMPLE_TRANSPORT=webhook\n{PURE_MESSAGE_MODE_ENV_KEY}=stream\n",
        encoding="utf-8",
    )
    assert load_config(env_path=env_file).pure_message_mode == "stream"

    env_file.write_text(f"{PURE_MESSAGE_MODE_ENV_KEY}=send\n", encoding="utf-8")
    assert load_config(env_path=env_file).pure_message_mode == "send"


def test_pure_message_mode_rejects_an_unknown_value(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{PURE_MESSAGE_MODE_ENV_KEY}=poll\n", encoding="utf-8")

    with pytest.raises(ValueError, match=PURE_MESSAGE_MODE_ENV_KEY):
        load_config(env_path=env_file)


def test_webhook_callback_defaults_are_empty(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.webhook_public_url == ""
    assert config.webhook_tls_cert == ""
    assert config.webhook_tls_key == ""
    assert config.webhook_auth_credentials == ""


def test_webhook_callback_keys_are_read(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://198.51.100.7:9000/webhook\n"
        "A2AT_SAMPLE_WEBHOOK_TLS_CERT=Orange/server.cer\n"
        "A2AT_SAMPLE_WEBHOOK_TLS_KEY=Orange/server_key_nopass.pem\n"
        "A2AT_SAMPLE_WEBHOOK_AUTH_CREDENTIALS=north:secret\n",
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.webhook_public_url == "https://198.51.100.7:9000/webhook"
    assert config.webhook_tls_cert == "Orange/server.cer"
    assert config.webhook_tls_key == "Orange/server_key_nopass.pem"
    assert config.webhook_auth_credentials == "north:secret"


def test_webhook_auth_credentials_require_user_and_password(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A2AT_SAMPLE_WEBHOOK_AUTH_CREDENTIALS=no-colon\n", encoding="utf-8")

    with pytest.raises(ValueError, match="expected user:password"):
        load_config(env_path=env_file)


def _ems_env_file(tmp_path: Path, extra: str = "") -> Path:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "A2AT_SAMPLE_DISCOVERY=ems\n"
        "A2AT_SAMPLE_EMS_HOST=ems.example\n"
        "A2AT_SAMPLE_EMS_TOKEN_USER=northbound\n"
        "A2AT_SAMPLE_EMS_TOKEN_VALUE=secret\n" + extra,
        encoding="utf-8",
    )
    return env_file


def test_ems_discovery_has_no_implicit_region(tmp_path: Path) -> None:
    """A real-EMS run must configure its region explicitly; the sample has no built-in value."""
    config = load_config(env_path=_ems_env_file(tmp_path))

    assert config.ems_region == ""


def test_ems_region_can_be_overridden(tmp_path: Path) -> None:
    config = load_config(
        env_path=_ems_env_file(
            tmp_path,
            "A2AT_SAMPLE_EMS_REGION=OtherRegion\n",
        )
    )

    assert config.ems_region == "OtherRegion"


def test_the_local_demo_keeps_the_neutral_region(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A2AT_SAMPLE_DISCOVERY=direct\n", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.ems_region == ""


def test_the_process_environment_wins_over_the_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A launcher script exporting a model must override the source .env, not be shadowed by it."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "A2AT_LANGUAGE=zh-CN\n"
        "ADK_MODEL_NAME=openai/deepseek-from-file\n"
        "ADK_MODEL_API_BASE=http://127.0.0.1:31943/v1\n"
        "ADK_MODEL_API_KEY=file-key\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("A2AT_LANGUAGE", "en-US")
    monkeypatch.setenv("ADK_MODEL_NAME", "openai/qwen3-32b")
    monkeypatch.setenv("ADK_MODEL_API_BASE", "http://71.77.65.40:8008/v1")
    monkeypatch.setenv("ADK_MODEL_API_KEY", "lab-key")

    config = load_config(env_path=env_file)

    assert config.language == "en-US"
    assert config.adk_model_name == "openai/qwen3-32b"
    assert config.adk_model_api_base == "http://71.77.65.40:8008/v1"
    assert config.adk_model_api_key == "lab-key"


def test_the_langfuse_ui_base_is_separate_from_the_reporting_endpoint(tmp_path: Path) -> None:
    """A proxy is the SDK endpoint, not the URL the browser opens."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LANGFUSE_BASE_URL=http://langfuse-proxy.internal:8080\n"
        "A2AT_SAMPLE_LANGFUSE_UI_BASE_URL=https://us.cloud.langfuse.com/\n",
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.langfuse_base_url == "http://langfuse-proxy.internal:8080"
    assert config.langfuse_ui_base_url == "https://us.cloud.langfuse.com"


def test_trace_span_level_defaults_to_phase(tmp_path: Path) -> None:
    config = load_config(env_path=tmp_path / "missing.env")

    assert config.trace_span_level == "phase"


@pytest.mark.parametrize("value", ["full", "phase", "minimal", "MINIMAL"])
def test_trace_span_level_accepts_supported_values(tmp_path: Path, value: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"A2AT_SAMPLE_TRACE_SPAN_LEVEL={value}\n", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.trace_span_level == value.lower()


def test_trace_span_level_rejects_an_unknown_value(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A2AT_SAMPLE_TRACE_SPAN_LEVEL=verbose\n", encoding="utf-8")

    with pytest.raises(ValueError, match="A2AT_SAMPLE_TRACE_SPAN_LEVEL"):
        load_config(env_path=env_file)


def test_the_sdk_env_defaults_to_the_packaged_prompt_resources(
    offline_config: SampleConfig, tmp_path: Path
) -> None:
    """The packaged slot schema is the single authoritative baseline."""
    import shutil

    from dotenv import dotenv_values
    from shared.sdk_env import prepare_sdk_env

    sdk_env = prepare_sdk_env(offline_config, tmp_path / "missing.env")
    try:
        values = dotenv_values(sdk_env.path)
        assert values["A2AT_PROMPT_SOURCE_TYPE"] == "packaged"
        assert "A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR" not in values
    finally:
        shutil.rmtree(sdk_env.directory)


def test_the_sdk_env_drops_an_inherited_local_prompt_root(
    offline_config: SampleConfig, tmp_path: Path
) -> None:
    """A stale ``local_file`` root must not replace the packaged resources."""
    import shutil

    from dotenv import dotenv_values
    from shared.sdk_env import prepare_sdk_env

    source = tmp_path / "source.env"
    source.write_text(
        "A2AT_PROMPT_SOURCE_TYPE=local_file\n"
        "A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR=/tmp/old-overlay\n",
        encoding="utf-8",
    )
    sdk_env = prepare_sdk_env(offline_config, source)
    try:
        values = dotenv_values(sdk_env.path)
        assert values["A2AT_PROMPT_SOURCE_TYPE"] == "packaged"
        assert "A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR" not in values
    finally:
        shutil.rmtree(sdk_env.directory)


# ---------------------------------------------------------------------------
# The model-backed judge was removed; the tester is deterministic-only
# ---------------------------------------------------------------------------


def test_the_sample_has_no_independent_judge_configuration(tmp_path: Path) -> None:
    """The judge model and its endpoint keys are no longer part of the sample config."""
    config = load_config(env_path=tmp_path / "missing.env")

    assert not hasattr(config, "judge_model")
    assert not hasattr(config, "judge_api_base")
    assert not hasattr(config, "judge_configured")



def test_trace_source_defaults_to_local(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    config = load_config(env_path=env_file)

    assert config.trace_source == "local"
    assert config.sdk_otlp_endpoint == ""
    assert config.sdk_otlp_protocol == "http/protobuf"


def test_trace_source_both_reads_the_explicit_endpoint(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "A2AT_SAMPLE_TRACE_SOURCE=both",
                "A2AT_SAMPLE_SDK_OTLP_ENDPOINT=http://collector.example:4318/",
                "A2AT_SAMPLE_SDK_OTLP_PROTOCOL=http/protobuf",
            ]
        ),
        encoding="utf-8",
    )

    config = load_config(env_path=env_file)

    assert config.trace_source == "both"
    assert config.sdk_otlp_endpoint == "http://collector.example:4318"
    assert config.sdk_otlp_protocol == "http/protobuf"


def test_an_unsupported_trace_source_fails_loudly(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A2AT_SAMPLE_TRACE_SOURCE=sdk\n", encoding="utf-8")

    with pytest.raises(ValueError, match="A2AT_SAMPLE_TRACE_SOURCE"):
        load_config(env_path=env_file)


def test_an_unsupported_sdk_otlp_protocol_fails_loudly(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("A2AT_SAMPLE_SDK_OTLP_PROTOCOL=http/json\n", encoding="utf-8")

    with pytest.raises(ValueError, match="A2AT_SAMPLE_SDK_OTLP_PROTOCOL"):
        load_config(env_path=env_file)


def test_build_adk_model_rejects_an_unsupported_provider(offline_config: SampleConfig) -> None:
    """ADK_MODEL_PROVIDER is printed as the backend; a value the code cannot honor must fail fast."""
    from dataclasses import replace

    live_config = replace(
        offline_config,
        model_mode=MODEL_MODE_LIVE,
        adk_model_name="gemini-2.0-flash",
        adk_model_provider="gemini",
    )

    with pytest.raises(ValueError, match=ADK_MODEL_PROVIDER_ENV_KEY):
        build_adk_model(live_config)
