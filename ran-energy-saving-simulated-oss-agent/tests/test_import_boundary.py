"""Import-boundary tests between the OSS Agent and its surrounds.

The product (``ossagent``), the infrastructure (``infra``) and the data model (``data_model``) must
not load the console at import time. The console may depend on the product, never the other way
around. Each product slice may import only its own package and the slices below it.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_PRODUCT_MODULES = (
    "ossagent.composition.wiring.client_runtime",
    "ossagent.run",
    "ossagent.negotiation.adapters",
    "ossagent.intent.adapters.adk",
    "data_model.messages",
    "infra.config",
    "infra.model_factory",
    "infra.sdk_env",
    "infra.traced_llm",
)

#: Prefixes each package may never import (its own package and lower slices are allowed).
_LAYER_RULES: dict[str, tuple[str, ...]] = {
    "data_model": ("ossagent", "infra", "console", "web"),
    "infra": ("ossagent", "console", "web"),
    "ossagent/a2a/a2a_client": (
        "ossagent.a2a.a2at_client",
        "ossagent.a2a.webhook",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.negotiation",
        "ossagent.run",
        "ossagent.scenarios",
        "ossagent.store",
        "console",
        "web",
    ),
    "ossagent/a2a/a2at_client/protocol": (
        "ossagent.a2a.a2a_client",
        "ossagent.a2a.a2at_client.flow",
        "ossagent.a2a.webhook",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.negotiation.adapters",
        "ossagent.run",
        "ossagent.scenarios",
        "ossagent.store",
        "console",
        "web",
    ),
    "ossagent/a2a/a2at_client/flow": (
        "ossagent.a2a.a2a_client",
        "ossagent.a2a.webhook",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.negotiation.adapters",
        "ossagent.run",
        "ossagent.scenarios",
        "console",
        "web",
    ),
    "ossagent/a2a/webhook": (
        "ossagent.a2a.a2a_client",
        "ossagent.a2a.a2at_client",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.negotiation",
        "ossagent.run",
        "ossagent.scenarios",
        "ossagent.store",
        "console",
        "web",
    ),
    "ossagent/intent": (
        "ossagent.a2a",
        "ossagent.composition",
        "ossagent.negotiation",
        "ossagent.run",
        "ossagent.scenarios",
        "ossagent.store",
        "console",
        "web",
    ),
    "ossagent/store": (
        "ossagent.a2a",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.negotiation",
        "ossagent.run",
        "ossagent.scenarios",
        "console",
        "web",
    ),
    "ossagent/negotiation/domain": (
        "ossagent.a2a",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.negotiation.adapters",
        "ossagent.negotiation.ports",
        "ossagent.run",
        "ossagent.scenarios",
        "ossagent.store",
        "console",
        "web",
    ),
    "ossagent/negotiation/ports": (
        "ossagent.a2a",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.negotiation.adapters",
        "ossagent.run",
        "ossagent.scenarios",
        "ossagent.store",
        "console",
        "web",
    ),
    "ossagent/negotiation/adapters": (
        "ossagent.a2a.a2a_client",
        "ossagent.a2a.a2at_client.flow",
        "ossagent.a2a.webhook",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.run",
        "ossagent.scenarios",
        "console",
        "web",
    ),
    "ossagent/run": (
        "ossagent.a2a.a2a_client",
        "ossagent.a2a.webhook",
        "ossagent.composition",
        "ossagent.intent",
        "ossagent.negotiation.adapters",
        "ossagent.scenarios",
        "console",
        "web",
    ),
    "ossagent/scenarios": (
        "ossagent.a2a",
        "ossagent.composition",
        "ossagent.negotiation",
        "ossagent.store",
        "console",
        "web",
    ),
    "ossagent/composition": ("console", "web"),
}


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


def _imported_modules(path: Path) -> list[str]:
    """Return every absolute module one source file imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.append(node.module)
    return names


def test_product_imports_do_not_load_the_web_console() -> None:
    """The OSS Agent and shared layers never import the console at module import time."""
    script = """
import importlib
import sys

for name in {modules!r}:
    importlib.import_module(name)

loaded = sorted(
    module
    for module in sys.modules
    if module == "console" or module.startswith("console.")
)
assert not loaded, loaded
print("boundary-ok")
""".format(modules=list(_PRODUCT_MODULES))
    result = _run(script)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "boundary-ok" in result.stdout


def test_the_runtime_imports_only_the_run_spec_contract() -> None:
    """The runtime may consume ``run.spec`` but not the concrete scenario assets."""
    script = """
import importlib
import sys

for name in {modules!r}:
    importlib.import_module(name)

forbidden = {{
    "ossagent.scenarios.scenario",
    "ossagent.scenarios.catalog",
}}
loaded = sorted(name for name in sys.modules if name in forbidden)
assert not loaded, loaded
print("run-spec-contract-ok")
""".format(modules=[
        "ossagent.composition.wiring.client_runtime",
        "ossagent.run",
        "ossagent.run.metrics",
    ])
    result = _run(script)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "run-spec-contract-ok" in result.stdout


@pytest.mark.parametrize(("directory", "forbidden"), sorted(_LAYER_RULES.items()))
def test_layer_import_boundaries(directory: str, forbidden: tuple[str, ...]) -> None:
    """Each package imports only its own package and the slices below it."""
    offenders: list[str] = []
    for path in sorted((PROJECT_ROOT / directory).rglob("*.py")):
        for name in _imported_modules(path):
            if any(
                name == prefix or name.startswith(prefix + ".")
                for prefix in forbidden
            ):
                offenders.append(f"{path.relative_to(PROJECT_ROOT)}: {name}")
    assert not offenders, offenders


def test_the_runtime_requires_a_run_catalog() -> None:
    """The core runtime has no default scenario catalog; the composition root supplies one."""
    script = """
import asyncio
from infra.config import load_config
from ossagent.composition.wiring.client_runtime import build_client_runtime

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
