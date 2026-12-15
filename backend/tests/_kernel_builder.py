"""The kernel as production builds it: no model loop.

One place builds it for the tests, so a change of the constructor is one edit.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from execution.model_loop.context import ContextCompiler
from execution.orchestrator.budget import BudgetPolicy
from execution.orchestrator.kernel import OrchestratorKernel
from execution.orchestrator.models import OrchestratorRunState
from tests.orchestrator_harness.fake_tools import (
    RecordingFakeToolRuntime,
    StaticFakeToolCatalog,
)
from tests.orchestrator_harness.in_memory import (
    InMemoryOrchestratorRunStore,
    InMemoryProjectionDriver,
)

from ._orchestrator_helpers import FixedClock, FixedIDs, ScriptedModelRuntime


def build_kernel(
    store: InMemoryOrchestratorRunStore,
    *,
    tool_runtime: Any = None,
    tool_catalog: Any = None,
    projection_driver: Any = None,
    clock: Any = None,
    id_factory: Any = None,
    kernel_type: Callable[..., OrchestratorKernel] = OrchestratorKernel,
    **ports: Any,
) -> OrchestratorKernel:
    """A kernel on ``store`` with no model loop; ``ports`` are passed on.

    A model call fails the test: the scripted runtime has no turn to give.
    """
    return kernel_type(
        run_store=store,
        model_runtime=ScriptedModelRuntime([]),
        context_compiler=ContextCompiler(),
        tool_runtime=tool_runtime or RecordingFakeToolRuntime(),
        tool_catalog=tool_catalog or StaticFakeToolCatalog(),
        budget_policy=BudgetPolicy(),
        projection_driver=projection_driver or InMemoryProjectionDriver(store),
        clock=clock or FixedClock(),
        id_factory=id_factory or FixedIDs(),
        **ports,
    )


async def stored(
    run: OrchestratorRunState,
    store: InMemoryOrchestratorRunStore | None = None,
) -> InMemoryOrchestratorRunStore:
    """An in-memory store that holds ``run``."""
    store = store or InMemoryOrchestratorRunStore()
    assert (await store.create(run, command_id="create")).outcome == "accepted"
    return store


__all__ = ["build_kernel", "stored"]
