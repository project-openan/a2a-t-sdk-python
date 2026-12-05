import warnings as warnings_module

import pytest
import requests
from urllib3.exceptions import InsecureRequestWarning

from console.tester.langfuse_export import client as client_module
from console.tester.langfuse_export.client import AuthError, LangfuseClient, NetworkError
from net_support import PROXY_SECRET, FakeResponse


def make_client(**kwargs):
    host = kwargs.pop("host", "https://example.test")
    return LangfuseClient(host, "pk-test", "sk-test", max_attempts=2, **kwargs)


def test_explicit_proxy_is_applied_and_ignores_env_no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    client = make_client(proxy="http://user:pass@proxy.corp:8080")
    assert client.proxies == {
        "http": "http://user:pass@proxy.corp:8080",
        "https": "http://user:pass@proxy.corp:8080",
    }
    assert client.session.proxies == client.proxies
    assert client.session.trust_env is True
    assert client.verify is True


def test_no_proxy_disables_env_and_trust_env(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://env.proxy:9999")
    client = make_client(no_proxy=True)
    assert client.proxies is None
    assert client.session.trust_env is False
    assert "https" not in client.session.proxies


def test_verify_priority_insecure_over_cacert():
    insecure = make_client(insecure=True, cacert="/tmp/ca.pem")
    assert insecure.verify is False
    assert insecure.session.verify is False
    custom_ca = make_client(cacert="/tmp/ca.pem")
    assert custom_ca.verify == "/tmp/ca.pem"
    default = make_client()
    assert default.verify is True


def test_407_maps_to_auth_error_without_credentials(monkeypatch):
    client = make_client(proxy=f"http://{PROXY_SECRET}@proxy.corp:8080")
    monkeypatch.setattr(client_module.time, "sleep", lambda *_: None)
    monkeypatch.setattr(client.session, "get", lambda *a, **k: FakeResponse(407, text="proxy says no"))
    with pytest.raises(AuthError) as info:
        client.get_json("/api/public/health")
    message = str(info.value)
    assert "proxy authentication failed" in message
    assert PROXY_SECRET not in message
    assert "proxy.corp:8080" in message


def test_proxy_error_maps_to_network_error(monkeypatch):
    client = make_client(proxy=f"http://{PROXY_SECRET}@proxy.corp:8080")
    monkeypatch.setattr(client_module.time, "sleep", lambda *_: None)

    def raise_proxy_error(*args, **kwargs):
        raise requests.exceptions.ProxyError("cannot connect to proxy")

    monkeypatch.setattr(client.session, "get", raise_proxy_error)
    with pytest.raises(NetworkError) as info:
        client.get_json("/api/public/health")
    message = str(info.value)
    assert "proxy.corp:8080" in message
    assert PROXY_SECRET not in message


def test_insecure_installs_warning_filter():
    make_client(insecure=True)
    filtered = [
        entry
        for entry in warnings_module.filters
        if entry[0] == "ignore" and entry[2] is InsecureRequestWarning
    ]
    assert filtered
