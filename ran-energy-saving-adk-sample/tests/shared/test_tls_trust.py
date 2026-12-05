"""Tests for the one-CA-bundle fan-out of the sample launcher."""

from __future__ import annotations

import os

import pytest
from shared.config import CA_BUNDLE_DERIVED_KEYS, export_ca_bundle_env

_DERIVED_KEYS = (
    "REQUESTS_CA_BUNDLE",
    "SSL_CERT_FILE",
    "OTEL_EXPORTER_OTLP_CERTIFICATE",
    "LANGFUSE_CACERT",
)


@pytest.fixture(autouse=True)
def _clear_ca_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the shell of the developer or CI out of the assertions.

    ``delenv`` alone records nothing when the key is already absent, so the raw writes of
    ``export_ca_bundle_env`` would survive the test and poison every later ``httpx`` client in
    the process. Setting and deleting records an undo even for an absent key.
    """
    for key in _DERIVED_KEYS:
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)


def test_every_http_stack_is_covered_by_the_constant() -> None:
    """The fan-out list and the documented stacks must stay the same set."""
    assert set(CA_BUNDLE_DERIVED_KEYS) == set(_DERIVED_KEYS)


def test_export_sets_the_bundle_for_every_stack() -> None:
    """requests, httpx, the OTel exporter and the tester read-back each read a different name."""
    applied = export_ca_bundle_env("C:/certs/ca.pem")

    assert set(applied) == set(_DERIVED_KEYS)
    for key in _DERIVED_KEYS:
        assert os.environ[key] == "C:/certs/ca.pem"


def test_an_explicit_variable_wins_over_the_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shell export stays the escape hatch, matching the sample's precedence rule."""
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/explicit/requests.pem")
    monkeypatch.setenv("SSL_CERT_FILE", "/explicit/ssl.pem")

    applied = export_ca_bundle_env("/bundle.pem")

    assert os.environ["REQUESTS_CA_BUNDLE"] == "/explicit/requests.pem"
    assert os.environ["SSL_CERT_FILE"] == "/explicit/ssl.pem"
    assert applied == ("OTEL_EXPORTER_OTLP_CERTIFICATE", "LANGFUSE_CACERT")
    assert os.environ["OTEL_EXPORTER_OTLP_CERTIFICATE"] == "/bundle.pem"
    assert os.environ["LANGFUSE_CACERT"] == "/bundle.pem"


def test_an_empty_bundle_changes_nothing() -> None:
    """An unset key keeps the previous behaviour of the demo."""
    assert export_ca_bundle_env("") == ()
    for key in _DERIVED_KEYS:
        assert key not in os.environ
