"""Ownership contract of the split tester service modules.

The implementation lives in the leaf modules; ``console.tester.service`` owns only the batch
manager. A name that drifts back into the manager module, or a leaf that forgets a declared
export, fails here instead of in an unrelated test.
"""

from __future__ import annotations

from console.tester import (
    coercion,
    common,
    constants,
    models,
    quality,
    service,
    snapshots,
    verdicts,
)

LEAF_MODULES = (coercion, common, constants, models, quality, snapshots, verdicts)


def test_each_leaf_module_exports_its_declared_surface() -> None:
    for module in LEAF_MODULES:
        for name in module.__all__:
            assert hasattr(module, name), f"{module.__name__}.{name}"


def test_the_service_module_owns_only_the_manager() -> None:
    assert service.__all__ == ["EvalBatchManager"]
    assert service.EvalBatchManager.__module__ == "console.tester.service"


def test_the_manager_does_not_re_export_the_leaf_surface() -> None:
    for module in LEAF_MODULES:
        for name in module.__all__:
            assert not hasattr(service, name), f"service re-exports {name}"
