"""Import-boundary tests between the OSS Agent and its demo surrounds.

The OSS Agent (``ossagent``), the shared infrastructure (``shared``) and the shared protocol
vocabulary (``protocol``) must not load the testing surrounds (``testing``) or the Web UI
(``web``) at import time. The reference server and the tester may depend on the product, never the
other way around.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_PRODUCT_MODULES = (
    "ossagent.runtime.client_runtime",
    "ossagent.runtime.service",
    "ossagent.decision.provider",
    "ossagent.understanding.processor",
    "protocol.messages",
    "shared.config",
    "shared.model_factory",
    "shared.sdk_env",
    "shared.traced_llm",
)

_REFERENCE_MODULES = (
    "testing.mock_ran_agent.pre_task_negotiation",
    "testing.mock_ran_agent.negotiation_policy",
    "testing.mock_ran_agent.server_app",
    "testing.mock_ran_agent.server_executor",
)


def _child_env() -> dict[str, str]:
    """Return the process environment with the sample root on ``PYTHONPATH``."""
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(PROJECT_ROOT), existing) if part
    )
    return env


def _run(script: str) -> subprocess.CompletedProcess[str]:
    """Run one import probe in a clean child interpreter."""
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_product_imports_do_not_load_the_testing_or_web_packages() -> None:
    """The OSS Agent and shared layers never import a demo surround at module import time."""
    script = """
import importlib
import sys

for name in {modules!r}:
    importlib.import_module(name)

loaded = sorted(
    module
    for module in sys.modules
    if module == "testing" or module.startswith("testing.")
    or module == "web" or module.startswith("web.")
)
assert not loaded, loaded
print("boundary-ok")
""".format(modules=list(_PRODUCT_MODULES))
    result = _run(script)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "boundary-ok" in result.stdout


def test_the_runtime_imports_only_the_business_contract() -> None:
    """The runtime may consume ``business.run_spec`` but not the concrete business assets."""
    script = """
import importlib
import sys

for name in {modules!r}:
    importlib.import_module(name)

forbidden = {{
    "ossagent.business.scenario",
    "ossagent.business.catalog",
    "ossagent.business.served_areas",
}}
loaded = sorted(name for name in sys.modules if name in forbidden)
assert not loaded, loaded
print("business-contract-ok")
""".format(modules=[
        "ossagent.runtime.client_runtime",
        "ossagent.runtime.service",
        "ossagent.runtime.run_metrics",
    ])
    result = _run(script)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "business-contract-ok" in result.stdout


def test_the_reference_server_imports_without_the_web_host() -> None:
    """The reference server is usable on its own; it must not pull in the Web UI."""
    script = """
import importlib
import sys

for name in {modules!r}:
    importlib.import_module(name)

loaded = sorted(module for module in sys.modules if module == "web" or module.startswith("web."))
assert not loaded, loaded
print("reference-ok")
""".format(modules=list(_REFERENCE_MODULES))
    result = _run(script)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "reference-ok" in result.stdout


def test_the_pure_a2a_agent_source_does_not_import_the_a2a_t_sdk() -> None:
    """The standard A2A agent is an independent implementation, not an A2A-T SDK wrapper."""
    import ast

    for relative in (
        "testing/mock_ran_agent/ems_knowledge.py",
        "testing/mock_ran_agent/pure_agent.py",
    ):
        tree = ast.parse((PROJECT_ROOT / relative).read_text(encoding="utf-8"))
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
            elif isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
        forbidden = sorted(
            name for name in imported if name == "a2a_t" or name.startswith("a2a_t.")
        )
        assert not forbidden, f"{relative} imports the A2A-T SDK: {forbidden}"


def test_the_runtime_requires_a_run_catalog() -> None:
    """The core runtime has no default scenario catalog; the composition root supplies one."""
    script = """
import asyncio
from shared.config import load_config
from ossagent.runtime.client_runtime import build_client_runtime

config = load_config()
try:
    asyncio.run(build_client_runtime(config, "information", "manual", "sse"))
except TypeError as exc:
    assert "catalog" in str(exc), exc
    print("catalog-required")
"""
    result = _run(script)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "catalog-required" in result.stdout
